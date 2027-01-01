"""Realtime admission and closure through production PostgreSQL and CLI paths."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import wave
from asyncio import to_thread
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO, StringIO
from pathlib import Path
from selectors import EVENT_READ, DefaultSelector
from struct import pack
from threading import Event
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import Mock

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from pydantic import SecretStr
from speechnexus_contracts.execution_models import SubmitExecutionRequest
from speechnexus_contracts.execution_stream import parse as parse_execution_stream_event
from speechnexus_contracts.execution_stream_models import ExecutionStreamControlEvent
from speechnexus_contracts.validation import validate_coordination
from sqlalchemy.engine import make_url
from starlette.testclient import WebSocketTestSession
from starlette.types import Message, Receive, Scope, Send
from starlette.websockets import WebSocketDisconnect
from tests.fake.execution import ScriptedAbort, ScriptedEngine
from tests.fake.runtime_intents import COMMAND, HOST, PLAN, REQUEST
from tests.integration.test_gateway_observation import observed_request
from tests.integration.test_gateway_submit_http import TOKEN
from tests.integration.test_realtime_sessions_http_pg import (
    _BINDING,
    _DIGEST,
    _PATH,
    _PROFILE,
    _client,
    _seed_reviewed_catalogue,
)
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_sessions_pg import database as session_database
from tests.support.execution_reader_database import isolated_reader_database
from tests.unit.gateway.test_vllm_asr import response_bytes

from speechnexus_backend.runtimes.realtime_cleanup_privileges import realtime_cleanup_grants
from speechnexus_backend.speech.application.binding_release_evidence import (
    ReleaseStagePin,
    VerifiedBindingRelease,
)
from speechnexus_backend.speech.domain.admission import (
    AdmitRecipe,
    ApprovedAdmissionRecipe,
    ApprovedStage,
)
from speechnexus_backend.speech.domain.owners import AcquireOwner, OwnerAuthority
from speechnexus_backend.speech.domain.public_jobs import canonical_digest, idempotency_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeConnectionAdmission,
    RealtimeSession,
    SessionConflictError,
    SessionCreateIntent,
    SessionOutcomeUnknownError,
    SessionRejectedError,
    SessionUnavailableError,
)
from speechnexus_backend.speech.domain.runtime_observations import (
    ObserveRuntimeIntent,
    VerifiedRuntimeReadiness,
)
from speechnexus_backend.speech.infrastructure.admission_codec import business_command_from_value
from speechnexus_backend.speech.infrastructure.coordination_grants import (
    DIMENSIONS,
    coordination_runtime_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_abort_intent_schema import (
    gateway_abort_grants,
    gateway_binding_barrier_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayConnectionError,
    GatewayExecutionClient,
    GatewayRejectedError,
)
from speechnexus_backend.speech.infrastructure.gateway_query_grants import (
    gateway_query_grants,
    gateway_query_target_grants,
)
from speechnexus_backend.speech.infrastructure.job_cancellation_fence_schema import (
    gateway_cancellation_fence_grants,
)
from speechnexus_backend.speech.infrastructure.leases_postgres import PostgresLeaseTransactions
from speechnexus_backend.speech.infrastructure.owners_postgres import PostgresOwnerTransactions
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechConnection, speech_pool
from speechnexus_backend.speech.infrastructure.public_job_admission_grants import (
    public_job_admission_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_admission_facts_postgres import (
    PostgresRealtimeAdmissionPlanner,
)
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    ApprovedRealtimeRecipe,
    RealtimeStagePin,
    realtime_admission_identity,
)
from speechnexus_backend.speech.infrastructure.realtime_session_fence_schema import (
    gateway_realtime_asr_segment_grants,
    gateway_realtime_fence_grants,
    gateway_realtime_pcm_profile_grants,
    gateway_realtime_stream_claim_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    realtime_session_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_policy import (
    PostgresRealtimeSessionPolicy,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
    SpeechCursor,
)
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_submit_requests
from speechnexus_backend.speech.infrastructure.runtime_codec import request_to_wire
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import prepare_observation
from speechnexus_backend.speech.infrastructure.runtime_postgres import PostgresRuntimeTransactions
from speechnexus_backend.workers import lease_reconciler
from speechnexus_gateway.app import create_app as create_gateway_app
from speechnexus_gateway.application.abort_execution import ExecutionAbortService
from speechnexus_gateway.application.barrier_control import GatewayBarrierService
from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.query_execution import ExecutionQueryService
from speechnexus_gateway.application.realtime_asr_segments import RealtimeAsrSegmentIntent
from speechnexus_gateway.application.realtime_stream_opening import RealtimeStreamOpening
from speechnexus_gateway.application.submit_execution import SubmitExecutionService
from speechnexus_gateway.domain.abort_intent import AbortExecutionRequest
from speechnexus_gateway.domain.asr import AsrPolicy
from speechnexus_gateway.domain.canonical import JsonValue, command_digest
from speechnexus_gateway.domain.fencing import BarrierRequest, IngressFence
from speechnexus_gateway.domain.file_execution import FileExecutionRuntime
from speechnexus_gateway.domain.realtime_stream import RealtimeStreamClaim, RealtimeStreamIdentity
from speechnexus_gateway.domain.recovery import MarkExecutionUnknown
from speechnexus_gateway.domain.submission import (
    CleanupState,
    ExecutionCleanupPendingError,
    ExecutionErrorCode,
    ExecutionState,
    GatewayBarrierFencedError,
    InvalidExecutionRequestError,
    LeaseNotActiveError,
    RecordStop,
    StaleFencingTokenError,
    StopEvidenceKind,
    SubmissionIdentity,
    SubmissionIntent,
    SubmissionStoreError,
    SubmitIntentConflictError,
    SubmitRequest,
    VerifiedStopEvidence,
)
from speechnexus_gateway.infrastructure.abort_authority import verify_abort_authority
from speechnexus_gateway.infrastructure.execution_reader import PostgresExecutionReader
from speechnexus_gateway.infrastructure.postgres_pool import gateway_pool
from speechnexus_gateway.infrastructure.process_ownership import ProcessIngressOwnership
from speechnexus_gateway.infrastructure.submit_postgres import PostgresSubmissionLedger
from speechnexus_gateway.infrastructure.submit_sql import from_unix_micros
from speechnexus_gateway.interfaces.execution_payloads import submit_request_from_payload
from speechnexus_gateway.interfaces.http.realtime_stream_socket import StreamEvents
from speechnexus_gateway.interfaces.realtime_stream_payloads import realtime_stream_open_identity
from speechnexus_gateway.settings import Settings as GatewaySettings
from speechnexus_portable_sql.clock import to_epoch_us

if TYPE_CHECKING:
    from speechnexus_gateway.application.realtime_asr_processing import (
        RealtimeAsrProcessorFactory,
        RealtimeAsrSegment,
        RealtimeAsrSegmentProcessor,
    )

pytestmark = pytest.mark.integration

_DEPLOYMENT = "test-deployment"
_WORKSPACE = "workspace-default"
_POLICY_REVISION = "policy-test"
_CONNECTION = "conn-original"
_OTHER_CONNECTION = "conn-competing"
_REALTIME_PREPARE_PATH = "/internal/v1/executions/realtime/prepare"
_REALTIME_STREAM_PATH = "/internal/v1/executions/realtime/stream"
_REALTIME_STREAM_URL = f"wss://testserver{_REALTIME_STREAM_PATH}"
_GATEWAY_HEADERS = {"Authorization": f"Bearer {TOKEN}"}
_RUNTIME_BINDING = replace(
    REQUEST.binding,
    binding_revision_id="binding-stream-asr-8",
    manifest_id="manifest-realtime",
    pool_id="asr-realtime",
)
_RUNTIME_PLAN = replace(
    PLAN,
    binding=_RUNTIME_BINDING,
    qualification_digest=_DIGEST,
    loading_policy="resident",
    realtime_reserved_slots=2,
)
_RUNTIME_REQUEST = replace(REQUEST, binding=_RUNTIME_BINDING)
_AUTHORITY = OwnerAuthority(_RUNTIME_BINDING.pool_id, COMMAND.owner_id, REQUEST.fencing_token)
_STAGE_PINS = (
    RealtimeStagePin("stage-preview", "asr_preview", REQUEST.instance_id),
    RealtimeStagePin("stage-review", "asr_review", REQUEST.instance_id),
)
_TABLES = (
    "speech_realtime_sessions",
    "speech_realtime_session_connections",
    "speech_realtime_session_closures",
    "speech_realtime_session_receipts",
    "admission_operations",
    "admission_attempts",
    "admission_requests",
    "admission_leases",
    "workspace_quotas",
    "host_nodes",
    "engine_instances",
    "coordination_jobs",
    "coordination_outbox",
    "speech_jobs",
    "submit_intents",
    "output_stream_heads",
    "output_sample_intervals",
    "execution_stop_evidence",
    "gateway_realtime_stream_claims",
)


@pytest.fixture
def database(request: pytest.FixtureRequest) -> Iterator[Database]:
    original: Callable[[], Iterator[Database]] = cast(Any, session_database).__wrapped__
    if "realtime_gateway_app_factory" not in request.fixturenames:
        yield from original()
        return

    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    # The real reader audit requires revoking PUBLIC privileges in a private database.
    with isolated_reader_database(url) as isolated, pytest.MonkeyPatch.context() as env:
        database_name = conninfo_to_dict(isolated)["dbname"]
        assert isinstance(database_name, str)
        isolated_url = make_url(url).set(database=database_name)
        env.setenv(
            "SPEECHNEXUS_TEST_DATABASE_URL", isolated_url.render_as_string(hide_password=False)
        )
        yield from original()


def _seed_ready_runtime(database: Database, url: str, now: datetime, expiry: datetime) -> None:
    with database.admin.transaction():
        database.admin.execute(
            sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(
                sql.Identifier(database.schema)
            )
        )
        database.admin.execute(
            "INSERT INTO resource_pools (pool_id, service_class, pool_state, owner_id, "
            "fencing_token, owner_state, owner_expires_at_us) VALUES "
            "(%s, 'realtime', 'active', %s, %s, 'active', %s)",
            (
                _AUTHORITY.pool_id,
                _AUTHORITY.owner_id,
                _AUTHORITY.fencing_token,
                to_epoch_us(expiry),
            ),
        )
        database.admin.execute(
            "INSERT INTO workspace_quotas (workspace_id, max_attempts, policy_revision) "
            "VALUES (%s, 4, %s)",
            (_WORKSPACE, _POLICY_REVISION),
        )
        columns = ["host_node_id", "memory_architecture", "node_state", "topology_digest"]
        values: tuple[object, ...] = (
            HOST.node_id,
            HOST.memory_architecture,
            HOST.node_state,
            HOST.topology_digest,
        )
        for prefix, resources in (
            ("allocatable_", HOST.capacity),
            ("held_", HOST.held),
            ("quarantined_", HOST.quarantined),
        ):
            columns.extend(prefix + dimension for dimension in DIMENSIONS)
            values += resources.values
        database.admin.execute(
            sql.SQL("INSERT INTO host_nodes ({}) VALUES ({})").format(
                sql.SQL(", ").join(map(sql.Identifier, columns)),
                sql.SQL(", ").join(sql.Placeholder() for _ in values),
            ),
            values,
        )

    # The setup principal publishes synthetic ready facts through the production
    # runtime adapter. Admission uses the separate, restricted test role below.
    runtime_pool = speech_pool(url, schema=database.schema, name="test-realtime-runtime-seed")
    try:
        runtime_pool.open()
        runtime = PostgresRuntimeTransactions(runtime_pool)
        created = runtime.create_runtime_intent(
            replace(COMMAND, request=_RUNTIME_REQUEST, approved_plan=_RUNTIME_PLAN)
        )
        assert created.outcome == "committed", created
        wire = request_to_wire(_RUNTIME_REQUEST)
        del wire["deadline_at"]
        wire.update(
            intent_state="succeeded",
            observed_instance_state="ready",
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        )
        prepared = prepare_observation(wire)
        readiness = VerifiedRuntimeReadiness(
            _RUNTIME_BINDING,
            REQUEST.instance_id,
            REQUEST.instance_generation,
            REQUEST.fencing_token,
            _RUNTIME_PLAN.topology_digest,
            _RUNTIME_PLAN.qualification_digest,
            "sha256:" + "e" * 64,
            to_epoch_us(now),
            to_epoch_us(expiry),
        )
        observed = runtime.observe_runtime(
            ObserveRuntimeIntent(
                prepared.observation, 1, 1, COMMAND.owner_id, prepared.document, readiness
            )
        )
        assert observed.outcome == "committed", observed
    finally:
        runtime_pool.close()


@dataclass
class AdmissionDatabase:
    database: Database
    now: datetime
    planner: PostgresRealtimeAdmissionPlanner

    def store(
        self,
        prepare: Callable[[SpeechCursor, RealtimeSession, str], AdmitRecipe] | None = None,
        *,
        database_clock: bool = False,
    ) -> PostgresRealtimeSessions:
        policy = PostgresRealtimeSessionPolicy()
        return PostgresRealtimeSessions(
            self.database.pool,
            policy.resolve,
            check_workspace=policy.check_workspace,
            prepare_connection=self.planner if prepare is None else prepare,
            timeout_seconds=10,
            clock=None if database_clock else lambda: self.now,
        )

    def create_session(self, store: PostgresRealtimeSessions) -> RealtimeSession:
        request = {"profile": _PROFILE, "modalities": ["asr"], "models": {"asr": _BINDING}}
        return store.create(
            SessionCreateIntent(
                _DEPLOYMENT, _WORKSPACE, None, canonical_digest(request), 30, request
            )
        )

    def rows(self, table: str) -> list[dict[str, Any]]:
        return self.database.admin.execute(
            sql.SQL("SELECT * FROM {} ORDER BY 1, 2").format(
                sql.Identifier(self.database.schema, table)
            )
        ).fetchall()

    def snapshot(self) -> dict[str, list[dict[str, Any]]]:
        return {table: self.rows(table) for table in _TABLES}


@pytest.fixture
def admission_database(database: Database) -> AdmissionDatabase:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    row = database.admin.execute("SELECT clock_timestamp() AS now").fetchone()
    assert row is not None
    now = row["now"].astimezone(UTC)
    expiry = now + timedelta(minutes=5)
    _seed_reviewed_catalogue(database)
    _seed_ready_runtime(database, url, now, expiry)
    for grant in (
        *public_job_admission_grants(database.schema, database.role),
        *realtime_session_grants(database.schema, database.role),
        *realtime_cleanup_grants(database.schema, database.role),
    ):
        database.admin.execute(grant)
    release = VerifiedBindingRelease(
        _RUNTIME_BINDING.binding_revision_id,
        _RUNTIME_BINDING.manifest_id,
        "reviewed-release",
        "production",
        _DIGEST,
        _DIGEST,
        _RUNTIME_BINDING.config_digest,
        now - timedelta(minutes=1),
        expiry,
        tuple(
            ReleaseStagePin(stage.stage_id, _DIGEST, "vllm", _DIGEST, "test", stage.stage_role)
            for stage in _STAGE_PINS
        ),
        _RUNTIME_PLAN.topology_digest,
        _RUNTIME_BINDING.target_node_id,
    )
    approved = ApprovedRealtimeRecipe(
        workspace_id=_WORKSPACE,
        workspace_policy_revision="1",
        recipe_revision="7",
        release=release,
        approved=ApprovedAdmissionRecipe(
            _RUNTIME_BINDING.binding_revision_id,
            _RUNTIME_BINDING.manifest_id,
            canonical_digest({"stages": [stage.stage_id for stage in _STAGE_PINS]}),
            _POLICY_REVISION,
            "realtime",
            tuple(ApprovedStage(stage.stage_id, 1, _RUNTIME_PLAN) for stage in _STAGE_PINS),
            to_epoch_us(expiry),
            frozenset({"concurrent_attempts"}),
        ),
        stage_pins=_STAGE_PINS,
    )
    row = database.admin.execute("SELECT clock_timestamp() AS now").fetchone()
    assert row is not None
    return AdmissionDatabase(
        database,
        row["now"],
        PostgresRealtimeAdmissionPlanner((approved,), max_command_bytes=65_536),
    )


def _must_not_prepare(
    cursor: SpeechCursor, session: RealtimeSession, connection_id: str
) -> AdmitRecipe:
    pytest.fail("An original pin must replay without consulting the current recipe or runtime")


def _wait_for_blocker(
    database: Database,
    blocker_pid: int,
    *,
    writer_role: str | None = None,
    relation: str = "",
) -> None:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        row = database.admin.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE usename = %s "
            "AND wait_event_type = 'Lock' AND query LIKE %s "
            "AND %s = ANY(pg_blocking_pids(pid))) AS waiting",
            (writer_role or database.role, f"%{relation}%", blocker_pid),
        ).fetchone()
        if row == {"waiting": True}:
            return
        time.sleep(0.01)
    pytest.fail("Expected an independent admission writer to wait on the observed PostgreSQL lock")


@contextmanager
def _pause_session_commit(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Future[int]]:
    ready: Future[int] = Future()
    allow_commit = Event()
    connect = database.pool.connection

    @contextmanager
    def pause(*, timeout: float) -> Iterator[SpeechConnection]:
        with connect(timeout=timeout) as connection:
            yield connection
            ready.set_result(connection.info.backend_pid)
            assert allow_commit.wait(timeout=6), "The test did not let cancellation commit"

    with monkeypatch.context() as scoped:
        scoped.setattr(database.pool, "connection", pause)
        try:
            yield ready
        finally:
            allow_commit.set()


def _assert_complete_admission(
    db: AdmissionDatabase,
    session: RealtimeSession,
    receipt: RealtimeConnectionAdmission,
    before: dict[str, list[dict[str, Any]]],
) -> None:
    identity = realtime_admission_identity(session, receipt.connection_id)
    assert receipt.stream_epoch == 1
    assert session.created_at <= receipt.admitted_at < session.expires_at
    assert receipt.fact.identity == identity
    assert {reservation.stage.stage_id for reservation in receipt.fact.reservations} == {
        stage.stage_id for stage in _STAGE_PINS
    }
    after = db.snapshot()
    [pin] = after["speech_realtime_session_connections"]
    [operation] = after["admission_operations"]
    [attempt] = after["admission_attempts"]
    [request] = after["admission_requests"]
    [job] = after["coordination_jobs"]
    assert after["speech_jobs"] == before["speech_jobs"] == []
    assert pin == {
        "deployment_id": session.deployment_id,
        "session_id": session.session_id,
        "connection_id": receipt.connection_id,
        "stream_epoch": receipt.stream_epoch,
        "operation_id": identity.operation_id,
        "attempt_id": identity.attempt_id,
        "admission_request_digest": request["request_digest"],
        "admitted_at": receipt.admitted_at,
    }
    assert (
        operation["operation_id"],
        operation["initial_attempt_id"],
        operation["current_attempt_id"],
    ) == (
        identity.operation_id,
        identity.attempt_id,
        identity.attempt_id,
    )
    for row in (attempt, request, job, *after["admission_leases"]):
        assert (row["operation_id"], row["attempt_id"]) == (
            identity.operation_id,
            identity.attempt_id,
        )
    assert attempt["service_class"] == "realtime"
    assert attempt["request_digest"] == request["request_digest"]
    assert {lease["lease_id"] for lease in after["admission_leases"]} == {
        reservation.stage.lease_id for reservation in receipt.fact.reservations
    }
    for lease in after["admission_leases"]:
        assert lease["lease_state"] == "reserved"
        assert lease["reserved_slots"] == 1
        assert lease["fencing_token"] == _AUTHORITY.fencing_token
    old_outbox = before["coordination_outbox"]
    [event] = [event for event in after["coordination_outbox"] if event not in old_outbox]
    assert len(after["coordination_outbox"]) == len(old_outbox) + 1
    assert event["job_id"] == job["job_id"]
    assert event["event_id"] == job["initial_event_id"]
    assert event["event_digest"] == job["initial_event_digest"]
    assert (
        after["workspace_quotas"][0]["held_attempts"]
        == before["workspace_quotas"][0]["held_attempts"] + 1
    )
    assert after["engine_instances"][0]["held_slots"] == before["engine_instances"][0][
        "held_slots"
    ] + len(_STAGE_PINS)
    for dimension, per_slot in zip(DIMENSIONS, _RUNTIME_PLAN.per_slot.values, strict=True):
        column = "held_" + dimension
        assert (
            after["host_nodes"][0][column]
            == before["host_nodes"][0][column] + len(_STAGE_PINS) * per_slot
        )


def test_admits_complete_recipe_and_replays_original_after_expiry(
    admission_database: AdmissionDatabase,
) -> None:
    db = admission_database
    store = db.store()
    session = db.create_session(store)
    before = db.snapshot()
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    assert receipt.connection_id == _CONNECTION
    _assert_complete_admission(db, session, receipt, before)
    assert store.get(_DEPLOYMENT, session.session_id).status == "admitting"
    assert store.get(_DEPLOYMENT, session.session_id).closed_at is None
    committed = db.snapshot()

    db.now = session.expires_at + timedelta(seconds=1)
    restarted = db.store(_must_not_prepare)
    assert restarted.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION) == receipt
    assert restarted.query_connection(_DEPLOYMENT, session.session_id, _CONNECTION) == receipt
    assert restarted.get(_DEPLOYMENT, session.session_id).status == "admitting"
    assert db.snapshot() == committed


@pytest.mark.parametrize("competitor", ["reserve", "cancel"])
def test_session_writer_waits_for_admission_and_cannot_replace_original(
    admission_database: AdmissionDatabase, competitor: str
) -> None:
    db = admission_database
    entered_prepare = Event()
    release_first = Event()
    first_pid: int | None = None

    def hold_first(
        cursor: SpeechCursor, session: RealtimeSession, connection_id: str
    ) -> AdmitRecipe:
        nonlocal first_pid
        cursor.execute("SELECT pg_backend_pid() AS pid")
        row = cursor.fetchone()
        assert row is not None
        first_pid = row["pid"]
        entered_prepare.set()
        assert release_first.wait(timeout=6), "The test did not release the winning writer"
        return db.planner(cursor, session, connection_id)

    first_store = db.store(hold_first)
    second_store = db.store(_must_not_prepare)
    session = db.create_session(first_store)
    before = db.snapshot()
    second: Future[RealtimeConnectionAdmission] | Future[RealtimeSession]
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(
            first_store.reserve_connection, _DEPLOYMENT, session.session_id, _CONNECTION
        )
        try:
            assert entered_prepare.wait(timeout=3)
            assert first_pid is not None
            if competitor == "reserve":
                second = workers.submit(
                    second_store.reserve_connection,
                    _DEPLOYMENT,
                    session.session_id,
                    _OTHER_CONNECTION,
                )
            else:
                second = workers.submit(
                    second_store.cancel, _DEPLOYMENT, session.session_id, "abort", None
                )
            _wait_for_blocker(db.database, first_pid)
        finally:
            release_first.set()
        receipt = first.result(timeout=5)
        if competitor == "reserve":
            with pytest.raises(SessionConflictError):
                second.result(timeout=5)
        else:
            pending = second.result(timeout=5)
            assert isinstance(pending, RealtimeSession)
            assert pending.status == "draining"
            assert not pending.cleanup_complete
    assert second_store.get(_DEPLOYMENT, session.session_id).closed_at is None
    assert second_store.query_connection(_DEPLOYMENT, session.session_id, _CONNECTION) == receipt
    _assert_complete_admission(db, session, receipt, before)


def test_expiry_while_waiting_for_pool_rolls_back_all_admission_state(
    admission_database: AdmissionDatabase,
) -> None:
    db = admission_database
    store = db.store()
    session = db.create_session(store)
    before = db.snapshot()
    with ThreadPoolExecutor(max_workers=1) as workers:
        with db.database.admin.transaction():
            db.database.admin.execute(
                sql.SQL("SELECT pool_id FROM {} WHERE pool_id = %s FOR UPDATE").format(
                    sql.Identifier(db.database.schema, "resource_pools")
                ),
                (_AUTHORITY.pool_id,),
            )
            waiting = workers.submit(
                store.reserve_connection, _DEPLOYMENT, session.session_id, _CONNECTION
            )
            _wait_for_blocker(db.database, db.database.admin.info.backend_pid)
            db.now = session.expires_at
        with pytest.raises(SessionRejectedError, match=r"^realtime_session_expired$"):
            waiting.result(timeout=5)
    assert store.get(_DEPLOYMENT, session.session_id).status == "expired"
    with pytest.raises(SessionOutcomeUnknownError):
        store.query_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    assert db.snapshot() == before


def test_pin_constraint_failure_rolls_back_all_admission_state(
    admission_database: AdmissionDatabase,
) -> None:
    db = admission_database
    store = db.store()
    session = db.create_session(store)
    before = db.snapshot()
    pin = sql.Identifier(db.database.schema, "speech_realtime_session_connections")
    db.database.admin.execute(
        sql.SQL("ALTER TABLE {} ADD CONSTRAINT refuse_test_pin CHECK (FALSE)").format(pin)
    )
    with pytest.raises(SessionUnavailableError):
        store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    assert db.snapshot() == before
    assert store.get(_DEPLOYMENT, session.session_id).status == "created"
    with pytest.raises(SessionOutcomeUnknownError):
        store.query_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    db.database.admin.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT refuse_test_pin").format(pin))
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    _assert_complete_admission(db, session, receipt, before)


def test_lost_post_commit_reply_recovers_only_original_pin(
    admission_database: AdmissionDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = admission_database
    store = db.store()
    session = db.create_session(store)
    before = db.snapshot()
    with pytest.raises(SessionOutcomeUnknownError):
        store.query_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    assert db.snapshot() == before
    original_connection = db.database.pool.connection

    @contextmanager
    def lose_reply(*, timeout: float) -> Iterator[object]:
        with original_connection(timeout=timeout) as connection:
            yield connection
        raise psycopg.OperationalError("synthetic lost reply after successful transaction commit")

    with monkeypatch.context() as scoped:
        scoped.setattr(db.database.pool, "connection", lose_reply)
        with pytest.raises(SessionOutcomeUnknownError):
            store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)

    committed = db.snapshot()
    restarted = db.store(_must_not_prepare)
    receipt = restarted.query_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    assert receipt.connection_id == _CONNECTION
    _assert_complete_admission(db, session, receipt, before)
    with pytest.raises(SessionConflictError):
        restarted.reserve_connection(_DEPLOYMENT, session.session_id, _OTHER_CONNECTION)
    with pytest.raises(SessionConflictError):
        restarted.query_connection(_DEPLOYMENT, session.session_id, _OTHER_CONNECTION)
    assert db.snapshot() == committed


def test_closed_session_cannot_reserve(admission_database: AdmissionDatabase) -> None:
    db = admission_database
    store = db.store(_must_not_prepare)
    session = db.create_session(store)
    assert store.cancel(_DEPLOYMENT, session.session_id, "abort", None).status == "closed"
    before = db.snapshot()
    with pytest.raises(SessionRejectedError, match=r"^realtime_session_closed$"):
        store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    assert db.snapshot() == before


@dataclass(frozen=True)
class ClosurePorts:
    leases: PostgresLeaseTransactions
    gateway: PostgresSubmissionLedger
    gateway_role: str
    gateway_dsn: SecretStr


@pytest.fixture
def closure_ports(admission_database: AdmissionDatabase) -> Iterator[ClosurePorts]:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    database = admission_database.database
    gateway_role = f"{database.schema}_gateway"
    password = "synthetic_realtime_gateway_test"
    role = sql.Identifier(gateway_role)
    dsn = SecretStr(make_conninfo(url, user=gateway_role, password=password))
    pool = gateway_pool(dsn.get_secret_value(), schema=database.schema)
    database.admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(role, sql.Literal(password))
    )
    try:
        for grant in (
            *coordination_runtime_grants(
                database.schema, speech_role=database.role, gateway_role=gateway_role
            ),
            *gateway_cancellation_fence_grants(database.schema, gateway_role),
            *gateway_binding_barrier_grants(database.schema, gateway_role),
            *gateway_realtime_fence_grants(database.schema, gateway_role),
            *gateway_realtime_pcm_profile_grants(database.schema, gateway_role),
            *gateway_realtime_stream_claim_grants(database.schema, gateway_role),
            *gateway_realtime_asr_segment_grants(database.schema, gateway_role),
            *gateway_abort_grants(database.schema, gateway_role),
        ):
            database.admin.execute(grant)
        pool.open()
        yield ClosurePorts(
            PostgresLeaseTransactions(database.pool),
            PostgresSubmissionLedger(pool, timeout_seconds=10, enforce_binding_barrier=True),
            gateway_role,
            dsn,
        )
    finally:
        pool.close()
        database.admin.execute(sql.SQL("DROP OWNED BY {}").format(role))
        database.admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(role))


@pytest.fixture
def realtime_gateway_app_factory(
    admission_database: AdmissionDatabase, closure_ports: ClosurePorts, tmp_path: Path
) -> Iterator[Callable[[RealtimeAsrProcessorFactory | None], FastAPI]]:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    db = admission_database.database
    name = db.schema + "_prepare_reader"
    role = sql.Identifier(name)
    password = "synthetic_realtime_prepare_reader"
    db.admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(role, sql.Literal(password))
    )
    try:
        for grant in (
            *gateway_query_target_grants(db.schema, closure_ports.gateway_role),
            *gateway_query_grants(db.schema, name),
        ):
            db.admin.execute(grant)
        runtime = Mock(spec=FileExecutionRuntime, max_command_bytes=65_536, running=True)
        binding = _RUNTIME_PLAN.binding

        def build(processor_factory: RealtimeAsrProcessorFactory | None) -> FastAPI:
            return create_gateway_app(
                settings=GatewaySettings(
                    control_database_url=closure_ports.gateway_dsn,
                    control_query_database_url=SecretStr(
                        make_conninfo(url, user=name, password=password)
                    ),
                    control_schema=db.schema,
                    node_id=binding.target_node_id,
                    gateway_id=binding.gateway_id,
                    component_token=SecretStr(TOKEN),
                    ingress_lock_directory=tmp_path,
                ),
                file_execution_factory=lambda _ingress, _ledger: runtime,
                realtime_asr_processor_factory=processor_factory,
            )

        yield build
        runtime.dispatch.assert_not_called()
        runtime.start.assert_not_called()
        runtime.observe.assert_not_called()
        runtime.abort.assert_not_called()
    finally:
        db.admin.execute(sql.SQL("DROP OWNED BY {}").format(role))
        db.admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(role))


@pytest.fixture
def realtime_prepare_app(
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
) -> FastAPI:
    return realtime_gateway_app_factory(None)


def _realtime_gateway_client(
    app: FastAPI, *, transport: httpx.AsyncBaseTransport | None = None
) -> GatewayExecutionClient:
    return GatewayExecutionClient(
        base_url="http://gateway",
        credential=SecretStr(TOKEN),
        timeout_seconds=3,
        max_retries=2,
        backoff_seconds=0,
        _transport=httpx.ASGITransport(app=app) if transport is None else transport,
    )


def _db_now(db: AdmissionDatabase) -> datetime:
    row = db.database.admin.execute("SELECT clock_timestamp() AS now").fetchone()
    assert row is not None
    now = row["now"]
    assert isinstance(now, datetime)
    return now


def _submission(
    db: AdmissionDatabase,
    session: RealtimeSession,
    receipt: RealtimeConnectionAdmission,
    stage_id: str,
) -> tuple[SubmitRequest, SubmissionIntent]:
    [stage_pin] = [stage for stage in _STAGE_PINS if stage.stage_id == stage_id]
    [reservation] = [item for item in receipt.fact.reservations if item.stage.stage_id == stage_id]
    stage = reservation.stage
    [lease] = [
        lease for lease in db.rows("admission_leases") if lease["lease_id"] == stage.lease_id
    ]
    command: dict[str, JsonValue] = {
        "schema_version": "1.0.0",
        "kind": "asr",
        "task_kind": "asr_realtime",
        "stage_role": stage_pin.stage_role,
        "resources": {
            "voice": None,
            "voice_material": None,
            "voice_kind": None,
            "vocabulary": [],
            "vocabulary_source": None,
            "pronunciation": [],
            "pronunciation_source": None,
        },
        "audio": {"stream_id": receipt.connection_id, "stream_epoch": receipt.stream_epoch},
        "parameters": {
            **session.plan.effective_configuration["parameters"]["asr"],
            "prompt": None,
            "temperature": 0,
            "response_format": "json",
            "timestamp_granularities": [],
        },
    }
    identity = SubmissionIdentity(
        submit_intent_id=f"submit-{stage.lease_id.removeprefix('lease-')}",
        lease_id=stage.lease_id,
        operation_id=receipt.fact.identity.operation_id,
        attempt_id=receipt.fact.identity.attempt_id,
        stage_id=stage.stage_id,
        workspace_id=session.workspace_id,
        pool_id=stage.pool_id,
        host_node_id=stage.host_node_id,
        gateway_id=stage.gateway_id,
        instance_id=stage.instance_id,
        instance_generation=stage.instance_generation,
        binding_revision_id=_RUNTIME_BINDING.binding_revision_id,
        policy_revision_id=_POLICY_REVISION,
        voice_revision_id=None,
        fencing_token=lease["fencing_token"],
        command_digest=command_digest(command),
        deadline_at=from_unix_micros(lease["deadline_at_us"]),
    )
    request = SubmitRequest(identity, command)
    validate_coordination("create_submit", request.effective_request)
    at = _db_now(db)
    return request, SubmissionIntent(identity, at, at, request.request_digest)


def _mark_unknown(
    db: AdmissionDatabase,
    ledger: PostgresSubmissionLedger,
    intent: SubmissionIntent,
) -> SubmissionIntent:
    return ledger.mark_execution_unknown(
        MarkExecutionUnknown.for_intent(
            intent, reason_code=ExecutionErrorCode.ENGINE_TRANSPORT_UNKNOWN, at=_db_now(db)
        )
    )


def _stop_evidence(
    db: AdmissionDatabase,
    intent: SubmissionIntent,
    *,
    kind: StopEvidenceKind = StopEvidenceKind.INSTANCE_TERMINATED_BY_CONTROLLER,
) -> VerifiedStopEvidence:
    return VerifiedStopEvidence(
        evidence_id=f"stop-{intent.identity.submit_intent_id}",
        submit_intent_id=intent.identity.submit_intent_id,
        evidence_kind=kind,
        evidence_digest="sha256:" + "e" * 64,
        observed_at_us=to_epoch_us(_db_now(db)),
        execution_stopped=True,
        resources_released=True,
        reason=None,
    )


def _assert_held_reservations(
    db: AdmissionDatabase,
    before: dict[str, list[dict[str, Any]]],
    *,
    remaining: set[str],
) -> None:
    leases = db.rows("admission_leases")
    assert {lease["stage_id"] for lease in leases} == {stage.stage_id for stage in _STAGE_PINS}
    for lease in leases:
        if lease["stage_id"] in remaining:
            assert lease["lease_state"] == "reserved" and lease["budget_released_at_us"] is None
        else:
            assert lease["lease_state"] == "released" and lease["cleanup_state"] == "complete"
            assert lease["budget_released_at_us"] is not None
    [attempt] = db.rows("admission_attempts")
    assert attempt["quota_state"] == ("held" if remaining else "released")
    _assert_held_budget(db, before, slots=len(remaining), attempts=int(bool(remaining)))


def _assert_held_budget(
    db: AdmissionDatabase,
    before: dict[str, list[dict[str, Any]]],
    *,
    slots: int,
    attempts: int,
) -> None:
    [quota] = db.rows("workspace_quotas")
    assert quota["held_attempts"] == before["workspace_quotas"][0]["held_attempts"] + attempts
    assert quota["quarantined_attempts"] == before["workspace_quotas"][0]["quarantined_attempts"]
    [instance] = db.rows("engine_instances")
    assert instance["held_slots"] == before["engine_instances"][0]["held_slots"] + slots
    assert instance["quarantined_slots"] == before["engine_instances"][0]["quarantined_slots"]
    [host] = db.rows("host_nodes")
    for dimension, per_slot in zip(DIMENSIONS, _RUNTIME_PLAN.per_slot.values, strict=True):
        held = "held_" + dimension
        quarantined = "quarantined_" + dimension
        assert host[held] == before["host_nodes"][0][held] + slots * per_slot
        assert host[quarantined] == before["host_nodes"][0][quarantined]


def test_cancel_releases_no_submit_and_recovers_original_receipt_after_lost_commit(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = admission_database
    store = db.store()
    session = db.create_session(store)
    baseline = db.snapshot()
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    headers = {"Idempotency-Key": "cancel-no-submit"}
    key = idempotency_digest(headers["Idempotency-Key"])
    location = f"{_PATH}/{session.session_id}"
    cancel_path = location + "/cancellations"
    request_body = {"mode": "abort"}
    original_connection = db.database.pool.connection

    @contextmanager
    def lose_reply(*, timeout: float) -> Iterator[object]:
        with original_connection(timeout=timeout) as connection:
            yield connection
        raise psycopg.OperationalError("synthetic loss of the committed cancellation receipt")

    with _client(db.database, _DEPLOYMENT) as http:
        with monkeypatch.context() as scoped:
            scoped.setattr(db.database.pool, "connection", lose_reply)
            lost = http.post(cancel_path, json=request_body, headers=headers)
            assert lost.status_code == 503
            assert lost.json()["error"]["code"] == "realtime_session_outcome_unknown"
        first = http.post(cancel_path, json=request_body, headers=headers)
        assert first.status_code == 202
        assert int(first.headers["Retry-After"]) > 0
        pending_document = first.json()
        assert pending_document["status"] == "draining"
        assert pending_document["cleanup_state"] == "pending"
        assert pending_document["closed_at"] is None
    restarted = db.store(_must_not_prepare, database_clock=True)
    accepted = restarted.cancel(_DEPLOYMENT, session.session_id, "abort", key)
    assert accepted.status == "draining" and accepted.closed_at is None
    assert not accepted.cleanup_complete
    assert restarted.closure_candidates(_DEPLOYMENT) == (session.session_id,)
    _assert_held_reservations(db, baseline, remaining={stage.stage_id for stage in _STAGE_PINS})

    closed = restarted.reconcile_closure(_DEPLOYMENT, session.session_id, closure_ports.leases)
    assert closed.status == "closed" and closed.cleanup_complete and closed.closed_at is not None
    assert restarted.get(_DEPLOYMENT, session.session_id) == closed
    _assert_held_reservations(db, baseline, remaining=set())
    [row] = db.rows("speech_realtime_session_closures")
    assert row["close_mode"] == "abort" and row["settled_at"] == closed.closed_at
    assert db.rows("submit_intents") == db.rows("execution_stop_evidence") == []
    assert db.rows("speech_jobs") == []
    assert restarted.closure_candidates(_DEPLOYMENT) == ()
    canonical = db.snapshot()
    with _client(db.database, _DEPLOYMENT) as http:
        read = http.get(location)
        assert read.status_code == 200
        document = read.json()
        assert document["status"] == "closed" and document["cleanup_state"] == "complete"
        assert datetime.fromisoformat(document["closed_at"]) == closed.closed_at
        replayed = http.post(cancel_path, json=request_body, headers=headers)
        assert replayed.status_code == 202
        assert replayed.json() == pending_document
    assert restarted.cancel(_DEPLOYMENT, session.session_id, "abort", key) == accepted
    assert (
        restarted.reconcile_closure(_DEPLOYMENT, session.session_id, closure_ports.leases) == closed
    )
    with pytest.raises(SessionConflictError):
        restarted.cancel(_DEPLOYMENT, session.session_id, "drain", key)
    request, intent = _submission(db, session, receipt, "stage-review")
    with pytest.raises(LeaseNotActiveError):
        closure_ports.gateway.add(intent, request_document=request.request_document)
    assert db.snapshot() == canonical


def test_abort_waits_for_trusted_stop_of_the_original_unknown_execution(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    baseline = db.snapshot()
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    request, intent = _submission(db, session, receipt, "stage-review")
    ledger = closure_ports.gateway
    assert ledger.add(intent, request_document=request.request_document) is None
    unknown = _mark_unknown(db, ledger, intent)
    assert unknown.execution_state is ExecutionState.UNKNOWN_QUARANTINED
    assert unknown.dispatched_at is None
    accepted = store.cancel(
        _DEPLOYMENT, session.session_id, "abort", canonical_digest("abort-unknown")
    )
    assert accepted.status == "draining" and not accepted.cleanup_complete
    _assert_held_reservations(db, baseline, remaining={"stage-preview", "stage-review"})

    restarted = db.store(_must_not_prepare, database_clock=True)
    assert (
        restarted.reconcile_closure(_DEPLOYMENT, session.session_id, closure_ports.leases)
        == accepted
    )
    assert restarted.get(_DEPLOYMENT, session.session_id) == accepted
    assert restarted.closure_candidates(_DEPLOYMENT) == (session.session_id,)
    _assert_held_reservations(db, baseline, remaining={"stage-review"})
    assert db.rows("execution_stop_evidence") == []
    retained = db.snapshot()
    assert (
        restarted.reconcile_closure(_DEPLOYMENT, session.session_id, closure_ports.leases)
        == accepted
    )
    assert db.snapshot() == retained

    sibling_request, sibling_intent = _submission(db, session, receipt, "stage-preview")
    with pytest.raises(LeaseNotActiveError):
        ledger.add(sibling_intent, request_document=sibling_request.request_document)
    evidence = _stop_evidence(db, intent, kind=StopEvidenceKind.ENGINE_ABORT_ACK)
    with pytest.raises(ExecutionCleanupPendingError):
        ledger.record_stop(RecordStop(evidence, ExecutionState.ABORTED))
    assert db.snapshot() == retained
    evidence = replace(evidence, evidence_kind=StopEvidenceKind.INSTANCE_TERMINATED_BY_CONTROLLER)
    stopped = ledger.record_stop(RecordStop(evidence, ExecutionState.ABORTED))
    assert stopped.identity == unknown.identity
    assert stopped.execution_state is ExecutionState.ABORTED
    _assert_held_reservations(db, baseline, remaining={"stage-review"})
    [stop] = db.rows("execution_stop_evidence")
    assert stop["submit_intent_id"] == unknown.identity.submit_intent_id
    assert stop["evidence_kind"] == "instance_terminated_by_controller"
    assert stop["execution_stopped"] == stop["resources_released"] == 1

    closed = restarted.reconcile_closure(_DEPLOYMENT, session.session_id, closure_ports.leases)
    assert closed.status == "closed" and closed.cleanup_complete and closed.closed_at is not None
    assert to_epoch_us(closed.closed_at) >= evidence.observed_at_us
    assert db.rows("execution_stop_evidence") == [stop]
    assert ledger.get(intent.identity.submit_intent_id) == stopped
    assert restarted.query_connection(_DEPLOYMENT, session.session_id, _CONNECTION) == receipt
    _assert_held_reservations(db, baseline, remaining=set())
    assert restarted.closure_candidates(_DEPLOYMENT) == ()


@pytest.mark.parametrize("source", ["cancel", "disconnect"])
def test_abort_escalates_durable_drain(
    admission_database: AdmissionDatabase, closure_ports: ClosurePorts, source: str
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    baseline = db.snapshot()
    store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    drain_key = canonical_digest("drain-before-disconnect")
    drained = store.cancel(_DEPLOYMENT, session.session_id, "drain", drain_key)
    assert drained.status == "draining" and not drained.cleanup_complete
    [first] = db.rows("speech_realtime_session_closures")
    assert first["close_mode"] == "drain" and first["close_source"] == "cancel"
    with pytest.raises(SessionConflictError):
        store.request_disconnect(_DEPLOYMENT, session.session_id, _OTHER_CONNECTION)
    assert db.rows("speech_realtime_session_closures") == [first]

    restarted = db.store(_must_not_prepare, database_clock=True)

    def abort() -> RealtimeSession:
        if source == "disconnect":
            return restarted.request_disconnect(_DEPLOYMENT, session.session_id, _CONNECTION)
        return restarted.cancel(
            _DEPLOYMENT, session.session_id, "abort", canonical_digest("escalate-abort")
        )

    assert abort() == drained
    [upgraded] = db.rows("speech_realtime_session_closures")
    assert upgraded == {**first, "close_mode": "abort", "close_source": source}
    assert abort() == drained
    assert (
        restarted.cancel(_DEPLOYMENT, session.session_id, "drain", canonical_digest("drain-again"))
        == drained
    )
    assert db.rows("speech_realtime_session_closures") == [upgraded]
    closed = restarted.reconcile_closure(_DEPLOYMENT, session.session_id, closure_ports.leases)
    assert closed.status == "closed" and closed.cleanup_complete
    assert restarted.cancel(_DEPLOYMENT, session.session_id, "drain", drain_key) == drained
    _assert_held_reservations(db, baseline, remaining=set())


def test_cleanup_scan_uses_admitted_lease_deadline_and_deployment_scope(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
) -> None:
    db = admission_database
    store = db.store()
    session = db.create_session(store)
    baseline = db.snapshot()
    store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    lease_deadline = from_unix_micros(db.rows("admission_leases")[0]["deadline_at_us"])
    assert lease_deadline > session.expires_at
    db.now = session.expires_at
    assert store.closure_candidates(_DEPLOYMENT) == ()
    assert (
        store.reconcile_closure(_DEPLOYMENT, session.session_id, closure_ports.leases).status
        == "admitting"
    )
    _assert_held_reservations(db, baseline, remaining={stage.stage_id for stage in _STAGE_PINS})
    assert db.rows("speech_realtime_session_closures") == []

    db.now = lease_deadline
    assert store.closure_candidates("another-deployment") == ()
    assert store.closure_candidates(_DEPLOYMENT, limit=1) == (session.session_id,)
    assert store.closure_candidates(_DEPLOYMENT, after_session_id=session.session_id) == ()
    closed = store.reconcile_closure(_DEPLOYMENT, session.session_id, closure_ports.leases)
    assert closed.status == "closed" and closed.cleanup_complete
    [row] = db.rows("speech_realtime_session_closures")
    assert (row["close_mode"], row["close_source"]) == ("abort", "deadline")
    assert row["requested_at"] == lease_deadline
    assert store.closure_candidates(_DEPLOYMENT) == ()
    _assert_held_reservations(db, baseline, remaining=set())


@pytest.fixture
def realtime_cleanup_env(admission_database: AdmissionDatabase) -> Iterator[dict[str, str]]:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    database = admission_database.database
    name = database.schema + "_cleanup"
    role = sql.Identifier(name)
    password = "synthetic_runtime_cleanup"
    database.admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(role, sql.Literal(password))
    )
    try:
        for grant in realtime_cleanup_grants(database.schema, name):
            database.admin.execute(grant)
        yield {
            "SPEECHNEXUS_REALTIME_CLEANUP_DATABASE_URL": make_conninfo(
                url, user=name, password=password
            ),
            "SPEECHNEXUS_DATABASE_SCHEMA": database.schema,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    finally:
        database.admin.execute(sql.SQL("DROP OWNED BY {}").format(role))
        database.admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(role))


def _cleanup_events(lines: list[bytes]) -> list[tuple[str, str]]:
    events: list[tuple[str, str]] = []
    for line in lines:
        try:
            document = json.loads(line)
        except UnicodeError, ValueError:
            pytest.fail("The realtime cleanup CLI emitted a non-JSON diagnostic")
        assert isinstance(document, dict)
        if document.get("event") == "realtime_session_cleanup":
            session_id = document["session_id"]
            decision = document["decision"]
            assert isinstance(session_id, str) and isinstance(decision, str)
            events.append((session_id, decision))
    return events


def _await_cleanup_events(process: subprocess.Popen[bytes], count: int) -> list[tuple[str, str]]:
    assert process.stdout is not None
    deadline = time.monotonic() + 15
    partial = b""
    events: list[tuple[str, str]] = []
    with DefaultSelector() as selector:
        selector.register(process.stdout, EVENT_READ)
        while len(events) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                pytest.fail(f"The cleanup CLI did not finish {count} passes: {events}")
            chunk = os.read(process.stdout.fileno(), 8192)
            if not chunk:
                pytest.fail(f"The cleanup CLI exited before {count} passes: {events}")
            *lines, partial = (partial + chunk).split(b"\n")
            events.extend(_cleanup_events(lines))
    return events[:count]


def _stop_cleanup_cli(process: subprocess.Popen[bytes]) -> int:
    if process.poll() is None:
        process.terminate()
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=5)
        pytest.fail("The cleanup CLI did not finish after SIGTERM")
    return process.returncode


def test_realtime_cleanup_cli_advances_past_pending_and_rediscovers_it_after_restart(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    realtime_cleanup_env: dict[str, str],
    tmp_path: Path,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    first, later = sorted(
        (db.create_session(store), db.create_session(store)), key=lambda session: session.session_id
    )
    baseline = db.snapshot()
    first_pin = store.reserve_connection(_DEPLOYMENT, first.session_id, _CONNECTION)
    later_pin = store.reserve_connection(_DEPLOYMENT, later.session_id, _OTHER_CONNECTION)
    request, intent = _submission(db, first, first_pin, "stage-review")
    ledger = closure_ports.gateway
    assert ledger.add(intent, request_document=request.request_document) is None
    unknown = _mark_unknown(db, ledger, intent)
    assert unknown.execution_state is ExecutionState.UNKNOWN_QUARANTINED
    assert unknown.dispatched_at is None

    # The later session mixes B's explicit no-dispatch fact with a stage that
    # never submitted. The former requires reading execution_release_guards.
    later_request, later_intent = _submission(db, later, later_pin, "stage-preview")
    assert ledger.add(later_intent, request_document=later_request.request_document) is None
    observation = observed_request(later_intent, unsent=True)
    unsent = ledger.record_execution_observation(
        replace(observation, observation=replace(observation.observation, observed_at=_db_now(db)))
    )
    assert unsent.execution_state is ExecutionState.FAILED
    assert unsent.cleanup_state is CleanupState.NOT_REQUIRED
    assert unsent.dispatched_at is None and unsent.engine_request_id is None
    for session in (first, later):
        accepted = store.cancel(
            _DEPLOYMENT,
            session.session_id,
            "abort",
            canonical_digest(["cleanup", session.session_id]),
        )
        assert accepted.status == "draining" and not accepted.cleanup_complete
    assert store.closure_candidates(_DEPLOYMENT) == (first.session_id, later.session_id)
    pending_ledger = db.snapshot()
    _assert_held_budget(db, baseline, slots=4, attempts=2)

    command = [
        sys.executable,
        "-m",
        "speechnexus_backend.workers.lease_reconciler",
        "--realtime-deployment-id",
        _DEPLOYMENT,
        "--limit",
        "1",
    ]
    with subprocess.Popen(
        [*command, "--watch", "--interval-seconds", "1"],
        env=realtime_cleanup_env,
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as watcher:
        try:
            events = _await_cleanup_events(watcher, 2)
            assert events == [(first.session_id, "pending"), (later.session_id, "settled")]
            assert watcher.poll() is None
        finally:
            watcher_returncode = _stop_cleanup_cli(watcher)
    assert watcher_returncode == 0
    assert store.get(_DEPLOYMENT, first.session_id).status == "draining"
    settled_later = store.get(_DEPLOYMENT, later.session_id)
    assert settled_later.status == "closed" and settled_later.cleanup_complete
    assert store.closure_candidates(_DEPLOYMENT) == (first.session_id,)
    _assert_held_budget(db, baseline, slots=1, attempts=1)
    assert {
        (row["operation_id"], row["stage_id"]): row["lease_state"]
        for row in db.rows("admission_leases")
    } == {
        (first_pin.fact.identity.operation_id, "stage-preview"): "released",
        (first_pin.fact.identity.operation_id, "stage-review"): "reserved",
        (later_pin.fact.identity.operation_id, "stage-preview"): "released",
        (later_pin.fact.identity.operation_id, "stage-review"): "released",
    }
    assert db.rows("submit_intents") == pending_ledger["submit_intents"]
    assert db.rows("execution_stop_evidence") == []

    # The worker may settle A's leases. B's execution observations have a separate role.
    with (
        psycopg.connect(
            realtime_cleanup_env["SPEECHNEXUS_REALTIME_CLEANUP_DATABASE_URL"], autocommit=True
        ) as restricted,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        restricted.execute(
            sql.SQL("UPDATE {} SET cleanup_state = 'complete' WHERE FALSE").format(
                sql.Identifier(db.database.schema, "submit_intents")
            )
        )
    stopped = ledger.record_stop(RecordStop(_stop_evidence(db, intent), ExecutionState.ABORTED))
    assert stopped.identity == unknown.identity
    gateway_facts = {
        table: db.rows(table) for table in ("submit_intents", "execution_stop_evidence")
    }

    restarted = subprocess.run(
        command,
        env=realtime_cleanup_env,
        cwd=tmp_path,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert restarted.returncode == 0
    assert _cleanup_events(restarted.stdout.splitlines()) == [(first.session_id, "settled")]
    settled_first = store.get(_DEPLOYMENT, first.session_id)
    assert settled_first.status == "closed" and settled_first.cleanup_complete
    assert store.get(_DEPLOYMENT, later.session_id) == settled_later
    assert store.closure_candidates(_DEPLOYMENT) == ()
    _assert_held_budget(db, baseline, slots=0, attempts=0)
    assert all(row["quota_state"] == "released" for row in db.rows("admission_attempts"))
    assert all(
        row["lease_state"] == "released" and row["budget_released_at_us"] is not None
        for row in db.rows("admission_leases")
    )
    for table in (
        "speech_realtime_session_connections",
        "speech_realtime_session_receipts",
        "speech_jobs",
    ):
        assert db.rows(table) == pending_ledger[table]
    assert {table: db.rows(table) for table in gateway_facts} == gateway_facts


@pytest.mark.parametrize("hold_before_commit", [False, True], ids=["committed", "lock-wait"])
def test_realtime_cancel_fences_new_gateway_submit_before_lease_release(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    monkeypatch: pytest.MonkeyPatch,
    hold_before_commit: bool,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    request, intent = _submission(db, session, receipt, "stage-review")
    key = canonical_digest("cancel-before-gateway-submit")
    before = db.snapshot()
    ledger = closure_ports.gateway

    if hold_before_commit:
        with ThreadPoolExecutor(max_workers=2) as workers:
            with _pause_session_commit(db.database, monkeypatch) as uncommitted:
                cancel = workers.submit(store.cancel, _DEPLOYMENT, session.session_id, "abort", key)
                blocker_pid = uncommitted.result(timeout=3)
                submit = workers.submit(
                    ledger.add, intent, request_document=request.request_document
                )
                _wait_for_blocker(
                    db.database,
                    blocker_pid,
                    writer_role=closure_ports.gateway_role,
                    relation="admission_attempts",
                )
                assert db.rows("speech_realtime_session_closures") == []
                assert db.rows("submit_intents") == []
            accepted = cancel.result(timeout=5)
            refused = submit.result(timeout=5)
    else:
        accepted = store.cancel(_DEPLOYMENT, session.session_id, "abort", key)
        refused = ledger.add(intent, request_document=request.request_document)

    assert accepted.status == "draining" and not accepted.cleanup_complete
    assert refused is not None and refused.refused_before_execution
    assert refused.identity == intent.identity
    assert refused.request_digest == intent.request_digest
    assert ledger.get(refused.identity.submit_intent_id) == refused
    assert store.query_connection(_DEPLOYMENT, session.session_id, _CONNECTION) == receipt
    after = db.snapshot()
    assert {table for table in after if after[table] != before[table]} == {
        "speech_realtime_session_closures",
        "speech_realtime_session_receipts",
        "submit_intents",
    }
    assert len(after["submit_intents"]) == 1
    assert all(lease["lease_state"] == "reserved" for lease in after["admission_leases"])
    assert store.cancel(_DEPLOYMENT, session.session_id, "abort", key) == accepted
    assert ledger.add(intent, request_document=request.request_document) == refused
    assert db.snapshot() == after


def test_realtime_gateway_replays_original_execution_after_cancellation(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    request, intent = _submission(db, session, receipt, "stage-review")
    ledger = closure_ports.gateway
    assert ledger.add(intent, request_document=request.request_document) is None
    at = _db_now(db)
    observation = observed_request(intent)
    original = ledger.record_execution_observation(
        replace(
            observation,
            observation=replace(observation.observation, dispatched_at=at, observed_at=at),
        )
    )
    assert original.execution_state is ExecutionState.EXECUTING
    assert store.cancel(_DEPLOYMENT, session.session_id, "abort", None).status == "draining"
    before = db.snapshot()
    assert ledger.add(intent, request_document=request.request_document) == original
    assert ledger.get(original.identity.submit_intent_id) == original
    assert store.query_connection(_DEPLOYMENT, session.session_id, _CONNECTION) == receipt
    assert db.snapshot() == before

    stop = _stop_evidence(db, intent, kind=StopEvidenceKind.ENGINE_ABORT_ACK)
    stopped = ledger.record_stop(RecordStop(stop, ExecutionState.ABORTED))
    closed = store.reconcile_closure(_DEPLOYMENT, session.session_id, closure_ports.leases)
    assert closed.status == "closed" and closed.cleanup_complete
    settled = db.snapshot()
    assert ledger.add(intent, request_document=request.request_document) == stopped
    assert db.snapshot() == settled


def test_realtime_gateway_without_fence_read_permission_fails_closed(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    request, intent = _submission(db, session, receipt, "stage-review")
    assert store.cancel(_DEPLOYMENT, session.session_id, "abort", None).status == "draining"
    before = db.snapshot()
    schema = db.database.schema
    role = closure_ports.gateway_role
    db.database.admin.execute(
        sql.SQL("REVOKE SELECT (session_id) ON {} FROM {}").format(
            sql.Identifier(schema, "speech_realtime_session_closures"), sql.Identifier(role)
        )
    )
    ledger = closure_ports.gateway
    with pytest.raises(SubmissionStoreError):
        ledger.add(intent, request_document=request.request_document)
    assert ledger.get(intent.identity.submit_intent_id) is None
    assert db.snapshot() == before

    for grant in gateway_realtime_fence_grants(schema, role):
        db.database.admin.execute(grant)
    refused = ledger.add(intent, request_document=request.request_document)
    assert refused is not None and refused.refused_before_execution


@pytest.mark.parametrize("changed_field", ["stream_id", "stream_epoch"])
def test_realtime_gateway_rejects_valid_command_for_a_different_stream(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    changed_field: str,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    request, intent = _submission(db, session, receipt, "stage-review")
    assert isinstance(request.command, dict)
    audio: dict[str, JsonValue] = {
        "stream_id": receipt.connection_id,
        "stream_epoch": receipt.stream_epoch,
    }
    audio[changed_field] = (
        _OTHER_CONNECTION if changed_field == "stream_id" else receipt.stream_epoch + 1
    )
    command = {**request.command, "audio": audio}
    identity = replace(intent.identity, command_digest=command_digest(command))
    altered = SubmitRequest(identity, command)
    validate_coordination("create_submit", altered.effective_request)
    mismatched = replace(intent, identity=identity, request_digest=altered.request_digest)
    before = db.snapshot()
    ledger = closure_ports.gateway
    with pytest.raises(InvalidExecutionRequestError):
        ledger.add(mismatched, request_document=altered.request_document)
    assert ledger.get(identity.submit_intent_id) is None
    assert db.snapshot() == before


@pytest.fixture
def realtime_abort_http_gateway(
    admission_database: AdmissionDatabase, closure_ports: ClosurePorts, tmp_path: Path
) -> Iterator[tuple[FastAPI, ScriptedAbort]]:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    database = admission_database.database
    reader_role = database.schema + "_reader"
    role = sql.Identifier(reader_role)
    password = "synthetic_realtime_abort_reader"
    reader_dsn = SecretStr(make_conninfo(url, user=reader_role, password=password))
    reader = gateway_pool(reader_dsn.get_secret_value(), schema=database.schema)
    writer = gateway_pool(closure_ports.gateway_dsn.get_secret_value(), schema=database.schema)
    binding = _RUNTIME_PLAN.binding
    database.admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(role, sql.Literal(password))
    )
    try:
        for grant in gateway_query_grants(database.schema, reader_role):
            database.admin.execute(grant)
        reader.open()
        writer.open()
        assert verify_abort_authority(writer, database.schema)
        owner = ProcessIngressOwnership(
            tmp_path, node_id=binding.target_node_id, gateway_id=binding.gateway_id
        )
        try:
            ingress = GatewayIngress(owner, timeout_seconds=1)
            ledger = closure_ports.gateway
            abort = ScriptedAbort(now=lambda: _db_now(admission_database))
            engine = ScriptedEngine()
            app = create_gateway_app(
                settings=GatewaySettings(
                    control_database_url=closure_ports.gateway_dsn,
                    control_query_database_url=reader_dsn,
                    control_schema=database.schema,
                    node_id=binding.target_node_id,
                    gateway_id=binding.gateway_id,
                    component_token=SecretStr(TOKEN),
                    ingress_lock_directory=tmp_path,
                ),
                barrier_control=GatewayBarrierService(ingress=ingress, ledger=ledger),
                execution_query=ExecutionQueryService(
                    ingress=ingress, ledger=PostgresExecutionReader(reader)
                ),
                submit_execution=SubmitExecutionService(
                    ingress=ingress, ledger=ledger, dispatch=engine, observation=engine
                ),
                abort_execution=ExecutionAbortService(
                    ingress=ingress,
                    ledger=ledger,
                    abort=abort,
                    finalize_realtime_asr=partial(
                        ledger.finalize_realtime_asr,
                        gateway_id=binding.gateway_id,
                        host_node_id=binding.target_node_id,
                    ),
                    durable_abort_enabled=True,
                ),
            )
            yield app, abort
        finally:
            owner.close()
    finally:
        writer.close()
        reader.close()
        database.admin.execute(sql.SQL("DROP OWNED BY {}").format(role))
        database.admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(role))


def test_cleanup_recovers_gateway_abort_receipt_and_waits_for_stop(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    realtime_cleanup_env: dict[str, str],
    realtime_abort_http_gateway: tuple[FastAPI, ScriptedAbort],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    baseline = db.snapshot()
    pin = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    request, intent = _submission(db, session, pin, "stage-review")
    ledger = closure_ports.gateway
    assert ledger.add(intent, request_document=request.request_document) is None
    identity = intent.identity
    scope = {"gateway_id": identity.gateway_id, "host_node_id": identity.host_node_id}
    opening = _stream_open(identity, pin)
    claim = ledger.claim_realtime_stream(
        opening, gateway_id=identity.gateway_id, host_node_id=identity.host_node_id
    )
    parameters = session.plan.effective_configuration["parameters"]["asr"]
    dispatch = ledger.begin_realtime_asr_segment(
        opening,
        claim,
        RealtimeAsrSegmentIntent(
            segment_seq=0,
            start_sample=0,
            end_sample=claim.pcm.sample_rate_hz // 10,
            sample_rate_hz=claim.pcm.sample_rate_hz,
            wire_pcm_digest="sha256:" + "a" * 64,
            native_pcm_digest="sha256:" + "b" * 64,
            native_sample_count=1600,
            policy=AsrPolicy(
                identity.policy_revision_id,
                language=parameters["language"],
                timeout_seconds=parameters["final_deadline_ms"] / 1000,
            ),
            served_model="asr-test-model",
        ),
        **scope,
    )
    pending = ledger.get(identity.submit_intent_id)
    assert pending is not None and pending.execution_state is ExecutionState.EXECUTING
    gateway_path = f"/internal/v1/executions/{identity.submit_intent_id}"
    abort_path = gateway_path + "/abort-intents"

    app, file_abort = realtime_abort_http_gateway
    requests: list[tuple[str, str, int]] = []
    lose_next_abort_response = True

    class RecordGatewayRequests(httpx.ASGITransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal lose_next_abort_response
            response = await super().handle_async_request(request)
            requests.append((request.method, request.url.path, response.status_code))
            if (
                lose_next_abort_response
                and request.method == "POST"
                and request.url.path == abort_path
            ):
                lose_next_abort_response = False
                await response.aclose()
                raise httpx.ReadTimeout("synthetic lost Gateway abort receipt", request=request)
            return response

    def open_client(**configuration: Any) -> GatewayExecutionClient:
        return GatewayExecutionClient(**configuration, _transport=RecordGatewayRequests(app=app))

    monkeypatch.setattr(lease_reconciler, "GatewayExecutionClient", open_client)
    for name, value in realtime_cleanup_env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL", "http://127.0.0.1")
    monkeypatch.setenv("SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL", TOKEN)

    def run_cleanup(
        *, gateway_id: str = identity.gateway_id, host_node_id: str = identity.host_node_id
    ) -> str:
        # Every invocation starts with fresh CLI settings and a restricted PostgreSQL pool.
        monkeypatch.setenv("SPEECHNEXUS_REALTIME_ABORT_GATEWAY_ID", gateway_id)
        monkeypatch.setenv("SPEECHNEXUS_REALTIME_ABORT_HOST_NODE_ID", host_node_id)
        output = StringIO()
        exit_code = lease_reconciler.main(
            ["--realtime-deployment-id", _DEPLOYMENT, "--limit", "1"], out=output
        )
        [(session_id, decision)] = _cleanup_events(output.getvalue().encode().splitlines())
        assert session_id == session.session_id
        assert exit_code == (
            lease_reconciler.EXIT_ALARM if decision == "unknown" else lease_reconciler.EXIT_CLEAN
        )
        return decision

    drained = store.cancel(
        _DEPLOYMENT, session.session_id, "drain", canonical_digest("drain-running")
    )
    assert drained.status == "draining" and not drained.cleanup_complete
    assert run_cleanup() == "pending"
    assert requests == [] and file_abort.calls == []
    assert db.rows("gateway_abort_intents") == []
    _assert_held_reservations(db, baseline, remaining={"stage-review"})

    assert (
        store.cancel(_DEPLOYMENT, session.session_id, "abort", canonical_digest("abort-running"))
        == drained
    )
    [closure] = db.rows("speech_realtime_session_closures")
    assert (closure["close_mode"], closure["close_source"]) == ("abort", "cancel")
    assert run_cleanup(gateway_id="gateway-other") == "pending"
    assert run_cleanup(host_node_id="host-other") == "pending"
    assert requests == [] and file_abort.calls == []
    assert db.rows("gateway_abort_intents") == []

    assert run_cleanup() == "unknown"
    assert requests == [("GET", gateway_path, 200), ("POST", abort_path, 200)]
    [abort] = db.rows("gateway_abort_intents")
    assert (
        abort["submit_intent_id"],
        abort["operation_id"],
        abort["attempt_id"],
        abort["fencing_token"],
        abort["reason"],
        abort["wait_timeout_ms"],
    ) == (
        identity.submit_intent_id,
        identity.operation_id,
        identity.attempt_id,
        identity.fencing_token,
        "client_cancelled",
        5000,
    )
    assert abort["received_at_us"] >= to_epoch_us(dispatch.recorded_at)
    assert abort["dispatch_attempts"] == 0 and abort["dispatch_outcome"] is None
    assert file_abort.calls == []
    assert ledger.get(identity.submit_intent_id) == pending
    assert db.rows("execution_stop_evidence") == []
    assert db.rows("speech_realtime_session_closures") == [closure]
    assert store.get(_DEPLOYMENT, session.session_id) == drained
    _assert_held_reservations(db, baseline, remaining={"stage-review"})

    assert run_cleanup() == "pending"
    assert requests == [
        ("GET", gateway_path, 200),
        ("POST", abort_path, 200),
        ("GET", gateway_path, 200),
    ]
    assert db.rows("gateway_abort_intents") == [abort]
    assert file_abort.calls == []
    _assert_held_reservations(db, baseline, remaining={"stage-review"})

    ledger.record_realtime_asr_segment_terminal(
        dispatch,
        engine_request_id=dispatch.engine_request_id,
        policy_digest=dispatch.intent.policy.digest,
        **scope,
    )
    stopped = ledger.finalize_realtime_asr(identity.submit_intent_id, **scope)
    assert stopped is not None and stopped.identity == identity
    assert stopped.execution_state is ExecutionState.ABORTED
    assert stopped.stop_evidence_kind is StopEvidenceKind.ENGINE_TERMINAL_RESPONSE
    [stop] = db.rows("execution_stop_evidence")
    assert stop["submit_intent_id"] == identity.submit_intent_id
    _assert_held_reservations(db, baseline, remaining={"stage-review"})
    assert run_cleanup() == "settled"
    assert len(requests) == 3
    closed = store.get(_DEPLOYMENT, session.session_id)
    assert closed.status == "closed" and closed.cleanup_complete and closed.closed_at is not None
    assert to_epoch_us(closed.closed_at) >= stop["observed_at_us"]
    assert db.rows("execution_stop_evidence") == [stop]
    assert db.rows("gateway_abort_intents") == [abort]
    _assert_held_reservations(db, baseline, remaining=set())


def _execution_stream_example(event_type: str) -> dict[str, Any]:
    root = Path(__file__).resolve().parents[2]
    schema = json.loads((root / "contracts/internal/execution-stream.schema.json").read_text())
    [example] = [event for event in schema["examples"] if event["type"] == event_type]
    return cast(dict[str, Any], example)


def _stream_open_event(
    identity: SubmissionIdentity, receipt: RealtimeConnectionAdmission, **changes: object
) -> dict[str, Any]:
    opening = {
        "output": None,
        "stream_id": receipt.connection_id,
        "stream_epoch": receipt.stream_epoch,
        "operation_id": identity.operation_id,
        "attempt_id": identity.attempt_id,
        "submit_intent_id": identity.submit_intent_id,
        "fencing_token": identity.fencing_token,
    }
    return _execution_stream_example("stream.open") | opening | changes


def _stream_open(
    identity: SubmissionIdentity, receipt: RealtimeConnectionAdmission, **changes: object
) -> RealtimeStreamIdentity:
    return realtime_stream_open_identity(_stream_open_event(identity, receipt, **changes))


def test_realtime_handoff_reconstructs_both_original_stages_read_only(
    admission_database: AdmissionDatabase,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    with pytest.raises(SessionOutcomeUnknownError):
        store.read_stream_handoff(_DEPLOYMENT, session.session_id, _CONNECTION)

    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    restarted = db.store(_must_not_prepare, database_clock=True)
    before = db.snapshot()
    with pytest.raises(SessionConflictError):
        restarted.read_stream_handoff(_DEPLOYMENT, session.session_id, _OTHER_CONNECTION)
    handoff = restarted.read_stream_handoff(_DEPLOYMENT, session.session_id, _CONNECTION)
    assert (
        handoff.deployment_id,
        handoff.workspace_id,
        handoff.session_id,
        handoff.connection_id,
        handoff.stream_epoch,
        handoff.operation_id,
        handoff.attempt_id,
        handoff.binding_revision_id,
        handoff.policy_revision_id,
    ) == (
        _DEPLOYMENT,
        _WORKSPACE,
        session.session_id,
        _CONNECTION,
        receipt.stream_epoch,
        receipt.fact.identity.operation_id,
        receipt.fact.identity.attempt_id,
        _RUNTIME_BINDING.binding_revision_id,
        _POLICY_REVISION,
    )
    assert (
        json.loads(handoff.effective_configuration_document) == session.plan.effective_configuration
    )
    assert json.loads(handoff.limits_document) == session.plan.limits
    assert json.loads(handoff.command_document) == session.plan.command
    leases = {lease["lease_id"]: lease for lease in before["admission_leases"]}
    stage_roles = {stage.stage_id: stage.stage_role for stage in _STAGE_PINS}
    assert len(handoff.stages) == len(leases) == 2
    assert {stage.stage_id: stage.stage_role for stage in handoff.stages} == stage_roles
    for stage in handoff.stages:
        lease = leases[stage.lease_id]
        for field in (
            "stage_id",
            "pool_id",
            "host_node_id",
            "gateway_id",
            "instance_id",
            "instance_generation",
            "fencing_token",
            "deadline_at_us",
        ):
            assert getattr(stage, field) == lease[field]
    assert db.snapshot() == before

    assert store.cancel(_DEPLOYMENT, session.session_id, "abort", None).status == "draining"
    closing = db.snapshot()
    assert restarted.read_stream_handoff(_DEPLOYMENT, session.session_id, _CONNECTION) == handoff
    assert db.snapshot() == closing

    [original] = closing["admission_operations"]
    document = json.loads(original["request_document"])
    # A coherent change to just the operation cannot override the admitted job's digest.
    document["stage_roles"] = {
        "stage-preview": stage_roles["stage-review"],
        "stage-review": stage_roles["stage-preview"],
    }
    changed = business_command_from_value(document, max_command_bytes=65_536)
    assert changed.request_digest != original["request_digest"]
    db.database.admin.execute(
        sql.SQL(
            "UPDATE {} SET request_document = %s, request_digest = %s WHERE operation_id = %s"
        ).format(sql.Identifier(db.database.schema, "admission_operations")),
        (changed.document, changed.request_digest, handoff.operation_id),
    )
    corrupted = db.snapshot()
    with pytest.raises(SessionUnavailableError):
        restarted.read_stream_handoff(_DEPLOYMENT, session.session_id, _CONNECTION)
    assert db.snapshot() == corrupted


def _realtime_prepare_requests(
    store: PostgresRealtimeSessions, session: RealtimeSession
) -> tuple[SubmitExecutionRequest, SubmitExecutionRequest]:
    handoff = store.read_stream_handoff(session.deployment_id, session.session_id, _CONNECTION)
    preview, review = sorted(
        build_realtime_submit_requests(handoff), key=lambda body: body["stage_id"]
    )
    assert (preview["stage_id"], review["stage_id"]) == ("stage-preview", "stage-review")
    return preview, review


def _assert_prepared_intent(row: dict[str, Any], request: SubmitRequest) -> None:
    assert row["submit_intent_id"] == request.identity.submit_intent_id
    assert row["command_digest"] == request.identity.command_digest
    assert row["request_document"] == request.request_document
    assert row["request_digest"] == request.request_digest
    assert row["execution_state"] == "submitting"
    assert row["engine_request_id"] is row["dispatched_at_us"] is None
    assert row["output_stream_id"] is row["sample_rate_hz"] is None
    assert row["generated_pcm_samples"] == 0


def test_realtime_websocket_closes_without_processor(
    admission_database: AdmissionDatabase, realtime_prepare_app: FastAPI
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    _, body = _realtime_prepare_requests(store, session)
    with TestClient(realtime_prepare_app) as http:
        response = http.post(_REALTIME_PREPARE_PATH, headers=_GATEWAY_HEADERS, json=body)
        assert response.status_code == 200, response.text
        prepared = db.snapshot()
        [stored] = prepared["submit_intents"]
        _assert_prepared_intent(stored, submit_request_from_payload(body, output_stream_id=None))
        assert prepared["gateway_realtime_stream_claims"] == []

        with (
            http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as socket,
            pytest.raises(WebSocketDisconnect) as unavailable,
        ):
            socket.receive_text()
        assert unavailable.value.code == 1013

    assert db.snapshot() == prepared


def _snx1_input(epoch: int, chunk_seq: int, start_sample: int, pcm: bytes) -> bytes:
    return (
        pack(
            ">4sBBHIIQII", b"SNX1", 1, 1, 0, epoch, chunk_seq, start_sample, len(pcm) // 2, len(pcm)
        )
        + pcm
    )


def _stream_commit_event(
    identity: SubmissionIdentity,
    receipt: RealtimeConnectionAdmission,
    *,
    start: int,
    end: int,
) -> dict[str, Any]:
    return _execution_stream_example("stream.asr.commit") | {
        "stream_id": receipt.connection_id,
        "stream_epoch": receipt.stream_epoch,
        "operation_id": identity.operation_id,
        "attempt_id": identity.attempt_id,
        "sample_span": {"start": start, "end": end},
    }


def _receive_stream_event(socket: WebSocketTestSession) -> ExecutionStreamControlEvent:
    return parse_execution_stream_event("ExecutionStreamControlEvent", socket.receive_json())


def _assert_stream_error(socket: WebSocketTestSession, code: str) -> None:
    event = _receive_stream_event(socket)
    assert event["type"] == "stream.error"
    assert event["error"]["code"] == code


@pytest.mark.parametrize(
    ("drain", "new_owner"),
    [
        pytest.param(False, None, id="missing-native-terminal"),
        pytest.param(True, None, id="drain"),
        pytest.param(True, "scheduler-after-drain", id="drain-fenced"),
    ],
)
def test_configured_realtime_websocket_calls_native_only_after_segment_commit(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drain: bool,
    new_owner: str | None,
) -> None:
    """The configured Gateway commits a send intent before the native POST."""
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    _, review = _realtime_prepare_requests(store, session)
    identity = submit_request_from_payload(review, output_stream_id=None).identity
    opening = _stream_open_event(identity, receipt)
    sample_rate_hz = opening["input"]["sample_rate_hz"]
    samples = sample_rate_hz // 10
    media = (pack("<h", 875) * samples, pack("<h", -1092) * samples)
    allow_terminal = (Event(), Event())
    seen: list[str] = []
    failures: list[Exception] = []
    token = "a1" * 32
    db_segments = "gateway_realtime_asr_segments"
    db_terminals = "gateway_realtime_asr_segment_terminals"
    drain_received = Event()
    stage_stopped = Event()
    if drain:
        drain_transport = StreamEvents.drain
        finalize_stage = PostgresSubmissionLedger.finalize_realtime_asr

        def observe_transport_close(events: StreamEvents) -> None:
            drain_transport(events)
            drain_received.set()

        def observe_stop(
            ledger: PostgresSubmissionLedger,
            submit_intent_id: str,
            *,
            gateway_id: str,
            host_node_id: str,
        ) -> SubmissionIntent | None:
            intent = finalize_stage(
                ledger, submit_intent_id, gateway_id=gateway_id, host_node_id=host_node_id
            )
            if (
                intent is not None
                and intent.identity == identity
                and intent.execution_state is ExecutionState.SUCCEEDED
            ):
                stage_stopped.set()
            return intent

        monkeypatch.setattr(StreamEvents, "drain", observe_transport_close)
        monkeypatch.setattr(PostgresSubmissionLedger, "finalize_realtime_asr", observe_stop)

    class Native(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _observe_request(self) -> tuple[int, str]:
            assert self.path == "/v1/audio/transcriptions"
            assert self.headers.get("Authorization") == f"Bearer {token}"
            request_id = self.headers["X-Request-ID"]
            assert request_id and request_id not in seen, "Duplicate native X-Request-ID"
            sequence = len(seen)
            seen.append(request_id)
            assert sequence < len(media), "Unexpected native POST"
            self.connection.settimeout(5)
            body = self.rfile.read(int(self.headers["Content-Length"]))
            with wave.open(BytesIO(body[body.index(b"RIFF") :]), "rb") as wav:
                assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16000, 1, 2)
                native_samples = wav.getnframes()
                native_digest = "sha256:" + sha256(wav.readframes(native_samples)).hexdigest()
            # The native server can only see committed facts through a different connection.
            with psycopg.connect(
                closure_ports.gateway_dsn.get_secret_value(),
                autocommit=True,
                connect_timeout=3,
                row_factory=dict_row,
            ) as reader:
                recorded = reader.execute(
                    sql.SQL(
                        "SELECT * FROM {} WHERE submit_intent_id = %s AND segment_seq = %s"
                    ).format(sql.Identifier(db.database.schema, db_segments)),
                    (identity.submit_intent_id, sequence),
                ).fetchone()
            assert recorded is not None, "Native POST arrived before its segment intent committed"
            assert recorded["native_request_id"] == request_id
            assert (recorded["stream_id"], recorded["stream_epoch"]) == (
                receipt.connection_id,
                receipt.stream_epoch,
            )
            assert (
                recorded["start_sample"],
                recorded["end_sample"],
                recorded["sample_rate_hz"],
            ) == (
                sequence * samples,
                (sequence + 1) * samples,
                sample_rate_hz,
            )
            assert recorded["wire_pcm_digest"] == "sha256:" + sha256(media[sequence]).hexdigest()
            assert recorded["native_sample_count"] == native_samples == 1600
            assert recorded["native_pcm_digest"] == native_digest
            assert all(not isinstance(value, bytes | memoryview) for value in recorded.values())
            return sequence, request_id

        def do_POST(self) -> None:
            try:
                sequence, request_id = self._observe_request()
            except Exception as error:
                failures.append(error)
                self.send_error(500, "Synthetic native request check failed")
                return
            payload = response_bytes(text=f"synthetic segment {sequence}").replace(
                b"transcribe-request-1", f"transcribe-{request_id}".encode()
            )
            if sequence == 1 and not drain:
                payload = payload.removesuffix(b"data: [DONE]\n\n")
            first, tail = payload.split(b"\n\n", 1)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Request-ID", request_id)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(first + b"\n\n")
            self.wfile.flush()
            if not allow_terminal[sequence].wait(timeout=5):
                failures.append(AssertionError("Gateway did not deliver preview before native EOF"))
                return
            self.wfile.write(tail)

    with HTTPServer(("127.0.0.1", 0), Native) as server, ThreadPoolExecutor(1) as executor:
        endpoint_file = tmp_path / "realtime-native-endpoint.json"
        target = {
            name: getattr(identity, name)
            for name in (
                "host_node_id",
                "gateway_id",
                "pool_id",
                "instance_id",
                "instance_generation",
                "binding_revision_id",
            )
        }
        endpoint = {
            "protocol": "vllm_api_key_v1",
            "target": target,
            "address": "127.0.0.1",
            "port": server.server_port,
            "served_model": "synthetic-asr",
            "bearer_token": token,
        }
        endpoint_file.write_text(
            json.dumps(
                endpoint
                | {"target": target | {"instance_generation": identity.instance_generation + 1}}
            ),
            encoding="utf-8",
        )
        endpoint_file.chmod(0o600)
        monkeypatch.setenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", "127.0.0.1")
        monkeypatch.setenv("SPEECHNEXUS_GATEWAY_REALTIME_ASR_ENDPOINT_FILE", str(endpoint_file))
        running = executor.submit(server.serve_forever, poll_interval=0.02)
        try:
            with TestClient(realtime_gateway_app_factory(None)) as http:
                prepared = http.post(_REALTIME_PREPARE_PATH, headers=_GATEWAY_HEADERS, json=review)
                assert prepared.status_code == 200, prepared.text
                before_open = db.snapshot()
                with http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as ws:
                    ws.send_json(opening)
                    _assert_stream_error(ws, "execution_fenced")
                assert db.snapshot() == before_open
                assert db.rows(db_segments) == [] and not seen

            endpoint_file.write_text(json.dumps(endpoint), encoding="utf-8")
            with TestClient(realtime_gateway_app_factory(None)) as http:
                prepared = http.post(_REALTIME_PREPARE_PATH, headers=_GATEWAY_HEADERS, json=review)
                assert prepared.status_code == 200, prepared.text
                with http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as ws:
                    ws.send_json(opening)
                    assert _receive_stream_event(ws)["type"] == "stream.opened"
                    for sequence, pcm in enumerate(media):
                        start, end = sequence * samples, (sequence + 1) * samples
                        ws.send_bytes(_snx1_input(receipt.stream_epoch, sequence, start, pcm))
                        ack = _receive_stream_event(ws)
                        assert ack["type"] == "stream.input.ack"
                        assert ack["accepted_through_sample"] == end
                        assert len(seen) == sequence
                        commit = _stream_commit_event(identity, receipt, start=start, end=end)
                        commit.update(seq=commit["seq"] + sequence * 2, segment_seq=sequence)
                        ws.send_json(commit)
                        preview = _receive_stream_event(ws)
                        assert preview["type"] == "stream.asr.preview"
                        assert preview["segment_seq"] == sequence
                        assert preview["text"] == f"synthetic segment {sequence}"
                        assert len(db.rows(db_terminals)) == sequence
                        if sequence == 1 and drain:
                            closing = store.cancel(_DEPLOYMENT, session.session_id, "drain", None)
                            assert closing.status == "draining" and not closing.cleanup_complete
                            ws.send_json(
                                {
                                    "type": "stream.close",
                                    "schema_version": commit["schema_version"],
                                    "sent_at": commit["sent_at"],
                                    "operation_id": identity.operation_id,
                                    "stream_id": receipt.connection_id,
                                    "stream_epoch": receipt.stream_epoch,
                                    "seq": commit["seq"] + 1,
                                    "mode": "drain",
                                    "reason": "client_close",
                                }
                            )
                            assert drain_received.wait(4), "Gateway did not accept the drain frame"
                            assert db.rows("execution_stop_evidence") == []
                            if new_owner is not None:
                                _seal_next_owner_barrier(
                                    db, closure_ports.gateway, identity, new_owner
                                )
                            allow_terminal[sequence].set()
                            if new_owner is None:
                                result = _receive_stream_event(ws)
                                assert result["type"] == "stream.asr.final"
                                assert result["segment_seq"] == sequence
                                assert result["sample_span"] == commit["sample_span"]
                                assert result["text"] == preview["text"]
                            with pytest.raises(WebSocketDisconnect) as drained:
                                ws.receive_text()
                            assert drained.value.code == (1000 if new_owner is None else 1008)
                            break
                        allow_terminal[sequence].set()
                        result = _receive_stream_event(ws)
                        if sequence == 0:
                            assert result["type"] == "stream.asr.final"
                            assert result["text"] == preview["text"]
                            [terminal] = db.rows(db_terminals)
                            assert terminal["engine_request_id"] == "transcribe-" + seen[0]
                            ws.send_json({**commit, "seq": commit["seq"] + 1})
                            _assert_stream_error(ws, "chunk_gap")
                        else:
                            assert result["type"] == "stream.asr.failed"
                            assert result["error"]["code"] == "cleanup_unknown"
                            with pytest.raises(WebSocketDisconnect) as closed:
                                ws.receive_text()
                            assert closed.value.code == 1011

                if drain:
                    assert stage_stopped.wait(5), "Gateway did not recover the durable stage close"
                assert (
                    http.post(
                        _REALTIME_PREPARE_PATH, headers=_GATEWAY_HEADERS, json=review
                    ).status_code
                    == 200
                )
                with http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as ws:
                    ws.send_json(opening)
                    _assert_stream_error(ws, "execution_fenced")
        finally:
            for release in allow_terminal:
                release.set()
            server.shutdown()
            running.result(timeout=5)
            assert not failures, failures

    assert len(set(seen)) == len(seen) == 2
    assert [row["native_request_id"] for row in db.rows(db_segments)] == seen
    [parent] = db.rows("submit_intents")
    if drain:
        assert [row["segment_seq"] for row in db.rows(db_terminals)] == [0, 1]
        assert parent["execution_state"] == "succeeded"
        [evidence] = db.rows("execution_stop_evidence")
        assert evidence["evidence_kind"] == "engine_terminal_response"
        assert evidence["execution_stopped"] == evidence["resources_released"] == 1
    else:
        assert [row["segment_seq"] for row in db.rows(db_terminals)] == [0]
        assert parent["execution_state"] == "executing"
        assert db.rows("execution_stop_evidence") == []


def test_realtime_pcm_view_is_read_only_and_pinned_to_the_original_job(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    _, review = _realtime_prepare_requests(store, session)
    identity = submit_request_from_payload(review, output_stream_id=None).identity
    operations = sql.Identifier(db.database.schema, "admission_operations")
    view = sql.Identifier(db.database.schema, "gateway_realtime_pcm_profiles")
    select_pcm = sql.SQL("SELECT * FROM {} WHERE lease_id = %s").format(view)
    bind = Mock(side_effect=AssertionError("A tampered admission cannot bind a processor"))

    with (
        TestClient(realtime_gateway_app_factory(bind)) as http,
        psycopg.connect(
            closure_ports.gateway_dsn.get_secret_value(), autocommit=True, row_factory=dict_row
        ) as gateway,
    ):
        response = http.post(_REALTIME_PREPARE_PATH, headers=_GATEWAY_HEADERS, json=review)
        assert response.status_code == 200, response.text
        prepared = db.snapshot()
        assert prepared["gateway_realtime_stream_claims"] == []
        [operation] = prepared["admission_operations"]
        [job] = prepared["coordination_jobs"]
        assert operation["request_digest"] == job["request_digest"]
        assert gateway.execute(select_pcm, (identity.lease_id,)).fetchall() == [
            {
                "lease_id": identity.lease_id,
                "stage_role": "asr_review",
                **session.plan.command["input"],
                **{
                    field: session.plan.limits[field]
                    for field in (
                        "input_credit_samples",
                        "max_message_bytes",
                        "max_input_chunk_ms",
                        "max_segment_ms",
                        "max_session_duration_ms",
                    )
                },
            }
        ]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            gateway.execute(
                sql.SQL("SELECT request_document FROM {} WHERE FALSE").format(operations)
            )
        assert gateway.execute(
            "SELECT has_any_column_privilege(%s, 'UPDATE') AS can_update", (view.as_string(),)
        ).fetchone() == {"can_update": False}
        with pytest.raises(
            (psycopg.errors.InsufficientPrivilege, psycopg.errors.ObjectNotInPrerequisiteState)
        ):
            gateway.execute(
                sql.SQL("UPDATE {} SET max_message_bytes = '2048' WHERE FALSE").format(view)
            )

        document = json.loads(operation["request_document"])
        document["limits"]["max_message_bytes"] = 2048
        changed = business_command_from_value(document, max_command_bytes=65_536)
        assert changed.request_digest != job["request_digest"]
        db.database.admin.execute(
            sql.SQL(
                "UPDATE {} SET request_document = %s, request_digest = %s WHERE operation_id = %s"
            ).format(operations),
            (changed.document, changed.request_digest, identity.operation_id),
        )
        tampered = db.snapshot()
        assert tampered == {
            **prepared,
            "admission_operations": [
                {
                    **operation,
                    "request_document": changed.document,
                    "request_digest": changed.request_digest,
                }
            ],
        }
        with http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as socket:
            socket.send_json(_stream_open_event(identity, receipt))
            _assert_stream_error(socket, "cleanup_unknown")
        assert gateway.execute(select_pcm, (identity.lease_id,)).fetchall() == []

    bind.assert_not_called()
    assert db.snapshot() == tampered


def test_realtime_websocket_rejects_pcm_before_processor_readiness(
    admission_database: AdmissionDatabase,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    _, review = _realtime_prepare_requests(store, session)
    identity = submit_request_from_payload(review, output_stream_id=None).identity
    binding_started = Event()
    pcm_received = Event()
    allow_processor_ready = Event()
    transcribe = Mock()

    class UnreadyRealtimeProcessor:
        async def transcribe(
            self, segment: RealtimeAsrSegment, *, on_preview: Callable[[str], Awaitable[None]]
        ) -> str:
            transcribe(segment)
            return "synthetic unexpected result"

    @asynccontextmanager
    async def bind(claim: RealtimeStreamClaim) -> AsyncIterator[RealtimeAsrSegmentProcessor]:
        assert claim.request.identity == identity
        binding_started.set()
        if not await to_thread(allow_processor_ready.wait, 5):
            raise RuntimeError("Test processor did not become ready")
        yield UnreadyRealtimeProcessor()

    app = realtime_gateway_app_factory(bind)

    async def observe_pcm(scope: Scope, receive: Receive, send: Send) -> None:
        async def observe() -> Message:
            message = await receive()
            if message["type"] == "websocket.receive" and "bytes" in message:
                pcm_received.set()
            return message

        await app(scope, observe, send)

    with TestClient(observe_pcm) as http:
        response = http.post(_REALTIME_PREPARE_PATH, headers=_GATEWAY_HEADERS, json=review)
        assert response.status_code == 200, response.text
        prepared = db.snapshot()
        with http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as socket:
            try:
                socket.send_json(_stream_open_event(identity, receipt))
                assert binding_started.wait(timeout=3), "The gateway did not bind the processor"
                socket.send_bytes(_snx1_input(receipt.stream_epoch, 0, 0, b"\x12\x00"))
                assert pcm_received.wait(timeout=3), "The gateway did not receive premature PCM"
                allow_processor_ready.set()
                with pytest.raises(WebSocketDisconnect) as denied:
                    socket.receive_text()
                assert denied.value.code == 1002
            finally:
                allow_processor_ready.set()

    [claim] = db.rows("gateway_realtime_stream_claims")
    assert claim["submit_intent_id"] == identity.submit_intent_id
    assert db.snapshot() == {**prepared, "gateway_realtime_stream_claims": [claim]}
    transcribe.assert_not_called()


def test_realtime_websocket_claims_and_transcribes_only_the_committed_pcm(
    admission_database: AdmissionDatabase,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
) -> None:
    """Exercise production transport and storage with a scripted ASR processor."""
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    preview, review = _realtime_prepare_requests(store, session)
    original = submit_request_from_payload(review, output_stream_id=None)
    identity = original.identity
    epoch = receipt.stream_epoch
    opening = _stream_open_event(identity, receipt, input_credit_samples=4)
    claims: list[RealtimeStreamClaim] = []
    segments: list[RealtimeAsrSegment] = []
    processor_ready = Event()
    opened_while_ready: list[bool] = []

    class ScriptedRealtimeProcessor:
        async def transcribe(
            self, segment: RealtimeAsrSegment, *, on_preview: Callable[[str], Awaitable[None]]
        ) -> str:
            segments.append(segment)
            await on_preview("synthetic first guess")
            await on_preview("synthetic revised guess")
            return "synthetic final"

    @asynccontextmanager
    async def bind(claim: RealtimeStreamClaim) -> AsyncIterator[RealtimeAsrSegmentProcessor]:
        claims.append(claim)
        processor = ScriptedRealtimeProcessor()
        processor_ready.set()
        try:
            yield processor
        finally:
            processor_ready.clear()

    app = realtime_gateway_app_factory(bind)

    async def observe_open(scope: Scope, receive: Receive, send: Send) -> None:
        async def observe(message: Message) -> None:
            if (
                message["type"] == "websocket.send"
                and "text" in message
                and json.loads(message["text"])["type"] == "stream.opened"
            ):
                opened_while_ready.append(processor_ready.is_set())
            await send(message)

        await app(scope, receive, observe)

    with TestClient(observe_open) as http:
        before_prepare = db.snapshot()
        with http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as socket:
            socket.send_json(opening)
            _assert_stream_error(socket, "execution_not_found")
        assert db.snapshot() == before_prepare

        for body in (preview, review):
            response = http.post(_REALTIME_PREPARE_PATH, headers=_GATEWAY_HEADERS, json=body)
            assert response.status_code == 200, response.text
        prepared = db.snapshot()
        assert prepared["gateway_realtime_stream_claims"] == []

        for url, headers in (
            (_REALTIME_STREAM_URL, {}),
            (_REALTIME_STREAM_URL, {"Authorization": "Bearer synthetic-wrong-credential"}),
            (_REALTIME_STREAM_PATH, _GATEWAY_HEADERS),
        ):
            with (
                pytest.raises(WebSocketDisconnect) as denied,
                http.websocket_connect(url, headers=headers),
            ):
                pytest.fail("The gateway accepted an unauthorized or insecure WebSocket")
            assert denied.value.code == 1008

        with http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as socket:
            socket.send_json({**opening, "stream_epoch": epoch + 1})
            _assert_stream_error(socket, "execution_fenced")
        with http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as socket:
            wrong_pcm = {**opening["input"], "sample_rate_hz": 16000}
            socket.send_json({**opening, "input": wrong_pcm})
            _assert_stream_error(socket, "unsupported_format")
        assert db.snapshot() == prepared
        assert not claims and not segments

        with http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as socket:
            socket.send_json(opening)
            opened = _receive_stream_event(socket)
            assert opened["type"] == "stream.opened"
            assert opened_while_ready == [True]
            assert (opened["stream_id"], opened["stream_epoch"]) == (receipt.connection_id, epoch)
            assert (opened["attempt_id"], opened["operation_id"]) == (
                identity.attempt_id,
                identity.operation_id,
            )
            assert (opened["submit_intent_id"], opened["fencing_token"]) == (
                identity.submit_intent_id,
                identity.fencing_token,
            )
            assert opened["input_kind"] == "pcm"
            assert opened["input_credit_samples"] == 4
            assert opened["max_message_bytes"] == session.plan.limits["max_message_bytes"]
            assert opened["max_message_bytes"] < opening["max_message_bytes"]
            [claim] = claims
            assert claim.request == original
            assert claim.pcm.stage_role == "asr_review"
            claimed = db.snapshot()
            assert claimed == {
                **prepared,
                "gateway_realtime_stream_claims": [
                    {
                        "submit_intent_id": identity.submit_intent_id,
                        "claimed_at_us": to_epoch_us(claim.claimed_at),
                    }
                ],
            }

            first_pcm = b"\x10\x00\x20\x00"
            second_pcm = b"\x30\x00\x40\x00"
            socket.send_bytes(_snx1_input(epoch + 1, 0, 0, first_pcm))
            _assert_stream_error(socket, "stale_epoch")
            socket.send_bytes(_snx1_input(epoch, 0, 0, first_pcm + second_pcm + b"\x50\x00"))
            _assert_stream_error(socket, "credit_exceeded")
            assert segments == []

            positions = [(0, 0, first_pcm, 2), (1, 2, second_pcm, 4)]
            prior_credit = opened["input_credit_samples"]
            for chunk_seq, start, pcm, accepted_through in positions:
                socket.send_bytes(_snx1_input(epoch, chunk_seq, start, pcm))
                ack = _receive_stream_event(socket)
                assert ack["type"] == "stream.input.ack"
                assert (ack["stream_id"], ack["stream_epoch"], ack["operation_id"]) == (
                    receipt.connection_id,
                    epoch,
                    identity.operation_id,
                )
                assert ack["accepted_through_sample"] == accepted_through
                assert max(prior_credit, accepted_through) <= ack["credit_samples"]
                prior_credit = ack["credit_samples"]
            assert segments == []

            commit = _stream_commit_event(identity, receipt, start=1, end=4)
            socket.send_json(commit)
            results = [_receive_stream_event(socket) for _ in range(3)]
            expected = (
                ("stream.asr.preview", 1, "synthetic first guess"),
                ("stream.asr.preview", 2, "synthetic revised guess"),
                ("stream.asr.final", 3, "synthetic final"),
            )
            for event, (kind, revision, transcript) in zip(results, expected, strict=True):
                assert event["type"] in ("stream.asr.preview", "stream.asr.final")
                assert event["type"] == kind
                assert (event["revision"], event["text"]) == (revision, transcript)
                assert event["segment_seq"] == commit["segment_seq"]
                assert event["sample_span"] == commit["sample_span"]
                assert (event["stream_id"], event["stream_epoch"]) == (receipt.connection_id, epoch)
                assert (event["operation_id"], event["attempt_id"]) == (
                    identity.operation_id,
                    identity.attempt_id,
                )
            assert results[0]["seq"] < results[1]["seq"] < results[2]["seq"]
            [segment] = segments
            assert (segment.segment_seq, segment.start_sample, segment.end_sample) == (0, 1, 4)
            assert segment.sample_rate_hz == opening["input"]["sample_rate_hz"]
            assert segment.pcm == first_pcm[2:] + second_pcm

            socket.send_json(commit)
            _assert_stream_error(socket, "chunk_gap")
            socket.send_json({**commit, "seq": commit["seq"] + 1})
            _assert_stream_error(socket, "chunk_gap")
            assert segments == [segment]

        assert db.snapshot() == claimed
        assert claims == [claim]
        assert segments == [segment]


def test_realtime_websocket_processor_exception_preserves_unknown_execution(
    admission_database: AdmissionDatabase,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    _, review = _realtime_prepare_requests(store, session)
    identity = submit_request_from_payload(review, output_stream_id=None).identity
    segments: list[RealtimeAsrSegment] = []

    class FailingRealtimeProcessor:
        async def transcribe(
            self, segment: RealtimeAsrSegment, *, on_preview: Callable[[str], Awaitable[None]]
        ) -> str:
            segments.append(segment)
            raise RuntimeError("synthetic processor failure")

    @asynccontextmanager
    async def bind(claim: RealtimeStreamClaim) -> AsyncIterator[RealtimeAsrSegmentProcessor]:
        assert claim.request.identity == identity
        yield FailingRealtimeProcessor()

    with TestClient(realtime_gateway_app_factory(bind)) as http:
        response = http.post(_REALTIME_PREPARE_PATH, headers=_GATEWAY_HEADERS, json=review)
        assert response.status_code == 200, response.text
        with http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as socket:
            socket.send_json(_stream_open_event(identity, receipt))
            assert _receive_stream_event(socket)["type"] == "stream.opened"
            claimed = db.snapshot()
            [claim] = claimed["gateway_realtime_stream_claims"]
            assert claim["submit_intent_id"] == identity.submit_intent_id
            assert claimed["execution_stop_evidence"] == []

            socket.send_bytes(_snx1_input(receipt.stream_epoch, 0, 0, b"\x12\x00"))
            assert _receive_stream_event(socket)["type"] == "stream.input.ack"
            commit = _stream_commit_event(identity, receipt, start=0, end=1)
            socket.send_json(commit)
            failed = _receive_stream_event(socket)
            assert failed["type"] == "stream.asr.failed"
            assert failed["error"]["code"] == "cleanup_unknown"
            assert failed["attempt_id"] == identity.attempt_id
            assert failed["segment_seq"] == commit["segment_seq"]
            assert failed["sample_span"] == commit["sample_span"]
            with pytest.raises(WebSocketDisconnect) as disconnected:
                socket.receive_text()
            assert disconnected.value.code == 1011

    [segment] = segments
    assert (segment.segment_seq, segment.start_sample, segment.end_sample) == (0, 0, 1)
    assert db.snapshot() == claimed


def test_realtime_websocket_fences_a_segment_result_after_durable_closure(
    admission_database: AdmissionDatabase,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    _, review = _realtime_prepare_requests(store, session)
    request = submit_request_from_payload(review, output_stream_id=None)
    identity = request.identity
    release_result = Event()
    result_returned = Event()

    class DelayedRealtimeProcessor:
        async def transcribe(
            self, segment: RealtimeAsrSegment, *, on_preview: Callable[[str], Awaitable[None]]
        ) -> str:
            assert (segment.segment_seq, segment.start_sample, segment.end_sample) == (0, 0, 1)
            await on_preview("synthetic provisional text before closure")
            assert await to_thread(release_result.wait, 5), (
                "Closure did not release the test adapter"
            )
            result_returned.set()
            return "synthetic late final"

    @asynccontextmanager
    async def bind(claim: RealtimeStreamClaim) -> AsyncIterator[RealtimeAsrSegmentProcessor]:
        assert claim.request == request
        yield DelayedRealtimeProcessor()

    with TestClient(realtime_gateway_app_factory(bind)) as http:
        response = http.post(_REALTIME_PREPARE_PATH, headers=_GATEWAY_HEADERS, json=review)
        assert response.status_code == 200, response.text
        with http.websocket_connect(_REALTIME_STREAM_URL, headers=_GATEWAY_HEADERS) as socket:
            socket.send_json(_stream_open_event(identity, receipt))
            opened = _receive_stream_event(socket)
            assert opened["type"] == "stream.opened"
            socket.send_bytes(_snx1_input(receipt.stream_epoch, 0, 0, b"\x12\x00"))
            ack = _receive_stream_event(socket)
            assert ack["type"] == "stream.input.ack"
            socket.send_json(_stream_commit_event(identity, receipt, start=0, end=1))
            try:
                preview = _receive_stream_event(socket)
                assert preview["type"] == "stream.asr.preview"
                before_closure = db.snapshot()
                closed = store.cancel(_DEPLOYMENT, session.session_id, "abort", None)
                assert closed.status == "draining" and not closed.cleanup_complete
                after_closure = db.snapshot()
                [closure] = after_closure["speech_realtime_session_closures"]
                assert after_closure == {
                    **before_closure,
                    "speech_realtime_session_closures": [closure],
                }
            finally:
                release_result.set()
            fence = _receive_stream_event(socket)
            assert fence["type"] == "stream.error" and fence["error"]["code"] == "execution_fenced"
            assert opened["seq"] < ack["seq"] < preview["seq"] < fence["seq"]
            assert result_returned.is_set()

    assert db.snapshot() == after_closure
    assert after_closure["execution_stop_evidence"] == []


async def test_stream_open_claims_original_submission_once(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    realtime_prepare_app: FastAPI,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    preview, body = _realtime_prepare_requests(store, session)
    preview_request = submit_request_from_payload(preview, output_stream_id=None)
    request = submit_request_from_payload(body, output_stream_id=None)
    identity = request.identity
    leases = {item.stage.stage_id: item.stage.lease_id for item in receipt.fact.reservations}
    for stage in (preview_request.identity, identity):
        assert (stage.operation_id, stage.attempt_id, stage.lease_id) == (
            receipt.fact.identity.operation_id,
            receipt.fact.identity.attempt_id,
            leases[stage.stage_id],
        )
    before = db.snapshot()
    assert before["submit_intents"] == before["gateway_realtime_stream_claims"] == []
    assert before["output_stream_heads"] == before["output_sample_intervals"] == []
    opening = _stream_open(identity, receipt)

    app = realtime_prepare_app
    calls: list[tuple[str, str]] = []
    lost_receipts: list[dict[str, Any]] = []

    class LoseFirstPrepareResponse(httpx.ASGITransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            response = await super().handle_async_request(request)
            calls.append((request.method, request.url.path))
            if request.method == "POST" and not lost_receipts:
                assert response.status_code == 200
                await response.aread()
                lost_receipts.append(response.json())
                await response.aclose()
                raise httpx.ReadError("synthetic loss of the committed prepare receipt")
            return response

    async with (
        app.router.lifespan_context(app),
        _realtime_gateway_client(app, transport=LoseFirstPrepareResponse(app=app)) as client,
    ):
        with pytest.raises(GatewayConnectionError) as lost:
            await client.prepare_realtime(body)
        assert lost.value.request_may_have_run is True
        assert calls == [("POST", "/internal/v1/executions/realtime/prepare")]
        [accepted] = lost_receipts
        assert accepted["idempotent_replay"] is False
        assert accepted["execution_state"] == "submitting"
        assert accepted["dispatched_at"] is accepted["engine_request_id"] is None
        assert accepted["submit_intent_id"] == identity.submit_intent_id
        assert accepted["command_digest"] == command_digest(request.command)
        prepared = db.snapshot()
        [stored] = prepared["submit_intents"]
        assert prepared == {**before, "submit_intents": [stored]}
        _assert_prepared_intent(stored, request)

        original = await client.query(identity.submit_intent_id)
        assert original["submit_intent_id"] == identity.submit_intent_id
        assert original["command_digest"] == accepted["command_digest"]
        assert original["execution_state"] == "submitting"
        assert db.snapshot() == prepared

        replayed = await client.prepare_realtime(body)
        assert replayed == {**accepted, "idempotent_replay": True}
        assert db.snapshot() == prepared

        preview_accepted = await client.prepare_realtime(preview)
        assert preview_accepted["idempotent_replay"] is False
        both_prepared = db.snapshot()
        [stored_preview] = [
            row
            for row in both_prepared["submit_intents"]
            if row["submit_intent_id"] == preview_request.identity.submit_intent_id
        ]
        _assert_prepared_intent(stored_preview, preview_request)
        assert both_prepared == {
            **prepared,
            "submit_intents": sorted(
                [stored, stored_preview], key=lambda row: row["submit_intent_id"]
            ),
        }

        stream_opening = app.state.realtime_stream_opening
        assert isinstance(stream_opening, RealtimeStreamOpening)
        start = _db_now(db)
        claim = stream_opening.claim(opening)
        assert claim.request == request
        assert start <= claim.claimed_at <= _db_now(db)
        after = db.snapshot()
        assert after == {
            **both_prepared,
            "gateway_realtime_stream_claims": [
                {
                    "submit_intent_id": identity.submit_intent_id,
                    "claimed_at_us": to_epoch_us(claim.claimed_at),
                }
            ],
        }

    async with app.router.lifespan_context(app), _realtime_gateway_client(app) as client:
        assert await client.prepare_realtime(body) == replayed
        assert await client.prepare_realtime(preview) == {
            **preview_accepted,
            "idempotent_replay": True,
        }
        with pytest.raises(SubmitIntentConflictError):
            app.state.realtime_stream_opening.claim(opening)

    table = sql.Identifier(db.database.schema, "gateway_realtime_stream_claims")
    with psycopg.connect(closure_ports.gateway_dsn.get_secret_value(), autocommit=True) as gateway:
        for statement in (
            sql.SQL("UPDATE {} SET claimed_at_us = 1 WHERE FALSE"),
            sql.SQL("DELETE FROM {} WHERE FALSE"),
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                gateway.execute(statement.format(table))
    assert db.snapshot() == after


async def test_realtime_prepare_rejects_stale_and_closed_authority(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    realtime_prepare_app: FastAPI,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    untouched, body = _realtime_prepare_requests(store, session)
    stale = body.copy()
    stale["fencing_token"] -= 1

    app = realtime_prepare_app
    async with app.router.lifespan_context(app), _realtime_gateway_client(app) as client:
        before = db.snapshot()
        with pytest.raises(GatewayRejectedError) as stale_error:
            await client.prepare_realtime(stale)
        assert stale_error.value.status_code == 409
        assert stale_error.value.gateway_code == "stale_fencing_token"
        assert db.snapshot() == before

        assert store.cancel(_DEPLOYMENT, session.session_id, "abort", None).status == "draining"
        closing = db.snapshot()
        with pytest.raises(GatewayRejectedError) as fenced_error:
            await client.prepare_realtime(body)
        assert fenced_error.value.status_code == 409
        assert fenced_error.value.gateway_code == "gateway_barrier_fenced"
        fenced = db.snapshot()
        [refused_row] = fenced["submit_intents"]
        refused = closure_ports.gateway.get(body["submit_intent_id"])
        assert refused is not None and refused.refused_before_execution
        assert fenced == {**closing, "submit_intents": [refused_row]}

        closed = store.reconcile_closure(_DEPLOYMENT, session.session_id, closure_ports.leases)
        assert closed.status == "closed" and closed.cleanup_complete
        settled = db.snapshot()
        with pytest.raises(GatewayRejectedError) as replay_error:
            await client.prepare_realtime(body)
        assert replay_error.value.status_code == 409
        assert replay_error.value.gateway_code == "gateway_barrier_fenced"
        with pytest.raises(GatewayRejectedError) as inactive_error:
            await client.prepare_realtime(untouched)
        assert inactive_error.value.status_code == 409
        assert inactive_error.value.gateway_code == "lease_not_active"
        assert db.snapshot() == settled


@pytest.mark.parametrize("changed_field", ["stream_epoch", "fencing_token"])
def test_stream_open_does_not_claim_a_different_identity(
    admission_database: AdmissionDatabase, closure_ports: ClosurePorts, changed_field: str
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    request, intent = _submission(db, session, receipt, "stage-review")
    ledger = closure_ports.gateway
    assert ledger.add(intent, request_document=request.request_document) is None
    identity = intent.identity
    value = (
        receipt.stream_epoch + 1 if changed_field == "stream_epoch" else identity.fencing_token - 1
    )
    opening = _stream_open(identity, receipt, **{changed_field: value})
    before = db.snapshot()
    expected_error = (
        InvalidExecutionRequestError if changed_field == "stream_epoch" else StaleFencingTokenError
    )
    with pytest.raises(expected_error):
        ledger.claim_realtime_stream(
            opening, gateway_id=identity.gateway_id, host_node_id=identity.host_node_id
        )
    assert db.snapshot() == before


def test_stream_open_rechecks_durable_fence_after_original_submit(
    admission_database: AdmissionDatabase, closure_ports: ClosurePorts
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    request, intent = _submission(db, session, receipt, "stage-review")
    ledger = closure_ports.gateway
    assert ledger.add(intent, request_document=request.request_document) is None
    identity = intent.identity
    opening = _stream_open(identity, receipt)
    _seal_next_owner_barrier(db, ledger, identity, "scheduler-after-open")
    before = db.snapshot()
    with pytest.raises(GatewayBarrierFencedError):
        ledger.claim_realtime_stream(
            opening, gateway_id=identity.gateway_id, host_node_id=identity.host_node_id
        )
    assert db.snapshot() == before


def _seal_next_owner_barrier(
    db: AdmissionDatabase,
    ledger: PostgresSubmissionLedger,
    identity: SubmissionIdentity,
    new_owner: str,
) -> None:
    # Simulate an elapsed owner lease without expiring the admitted execution.
    previous = db.database.admin.execute(
        sql.SQL(
            "UPDATE {} SET owner_expires_at_us = %s WHERE pool_id = %s RETURNING version"
        ).format(sql.Identifier(db.database.schema, "resource_pools")),
        (to_epoch_us(_db_now(db) - timedelta(seconds=1)), identity.pool_id),
    ).fetchone()
    assert previous is not None
    acquired = PostgresOwnerTransactions(db.database.pool).acquire_owner(
        AcquireOwner(identity.pool_id, new_owner, previous["version"], ttl_ms=30_000)
    )
    assert acquired.outcome == "committed"
    higher = identity.fencing_token + 1
    barrier = ledger.seal_barrier(
        IngressFence(
            identity.gateway_id,
            identity.host_node_id,
            BarrierRequest(identity.pool_id, new_owner, higher, abort_in_flight=False),
        )
    )
    assert barrier.min_fencing_token == higher


def test_stream_open_waits_for_the_actual_close_lock(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    request, intent = _submission(db, session, receipt, "stage-review")
    ledger = closure_ports.gateway
    assert ledger.add(intent, request_document=request.request_document) is None
    identity = intent.identity
    opening = _stream_open(identity, receipt)
    before = db.snapshot()
    with ThreadPoolExecutor(max_workers=2) as workers:
        with _pause_session_commit(db.database, monkeypatch) as uncommitted:
            cancel = workers.submit(store.cancel, _DEPLOYMENT, session.session_id, "abort", None)
            blocker_pid = uncommitted.result(timeout=3)
            claim = workers.submit(
                ledger.claim_realtime_stream,
                opening,
                gateway_id=identity.gateway_id,
                host_node_id=identity.host_node_id,
            )
            _wait_for_blocker(
                db.database,
                blocker_pid,
                writer_role=closure_ports.gateway_role,
                relation="admission_attempts",
            )
            assert db.snapshot() == before
        assert cancel.result(timeout=5).status == "draining"
        with pytest.raises(GatewayBarrierFencedError):
            claim.result(timeout=5)
    after = db.snapshot()
    [closure] = after["speech_realtime_session_closures"]
    assert closure["close_mode"] == "abort" and closure["settled_at"] is None
    assert after == {**before, "speech_realtime_session_closures": [closure]}


def test_stream_open_is_fenced_by_the_original_gateway_abort_receipt(
    admission_database: AdmissionDatabase, closure_ports: ClosurePorts
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    session = db.create_session(store)
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    request, intent = _submission(db, session, receipt, "stage-review")
    ledger = closure_ports.gateway
    assert ledger.add(intent, request_document=request.request_document) is None
    identity = intent.identity
    opening = _stream_open(identity, receipt)
    ledger.receive_abort(
        AbortExecutionRequest(
            submit_intent_id=identity.submit_intent_id,
            operation_id=identity.operation_id,
            attempt_id=identity.attempt_id,
            fencing_token=identity.fencing_token,
            reason="client_cancelled",
            wait_timeout_ms=5_000,
        )
    )
    [abort] = db.rows("gateway_abort_intents")
    assert abort["submit_intent_id"] == identity.submit_intent_id
    assert abort["dispatched_at_us"] is None
    assert store.get(_DEPLOYMENT, session.session_id).status == "admitting"
    before = db.snapshot()

    with pytest.raises(GatewayBarrierFencedError):
        ledger.claim_realtime_stream(
            opening, gateway_id=identity.gateway_id, host_node_id=identity.host_node_id
        )
    assert db.snapshot() == before
    assert db.rows("gateway_abort_intents") == [abort]
