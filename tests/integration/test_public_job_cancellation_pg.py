"""Public Job cancellation on isolated PostgreSQL; no skip counts as evidence."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from tests.integration.test_public_jobs_http import (
    PASSWORD,
    PREFIX,
    JobSandbox,
    _settings_for,
)
from tests.integration.test_public_jobs_http import jobs_db as jobs_db

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.runtimes.job_cancellation_runtime import (
    JobCancellationRuntime,
    JobCancellationSettings,
    _PublicJobsSettlement,
)
from speechnexus_backend.speech.application.job_cancellation import (
    CancellationCapacity,
    JobCancellationService,
    StopObservation,
)
from speechnexus_backend.speech.application.job_cancellation_reconciliation import (
    JobCancellationReconciler,
    Judgment,
)
from speechnexus_backend.speech.application.job_dispatcher import JobDispatcher
from speechnexus_backend.speech.application.public_jobs import (
    IdempotencyConflictError,
    JobCleanupPendingError,
)
from speechnexus_backend.speech.domain.job_dispatch import (
    DispatchLimits,
    DispatchRequestUnavailableError,
    ExecutionSubmission,
    submit_intent_identity,
)
from speechnexus_backend.speech.domain.public_jobs import PublicJobNotFoundError
from speechnexus_backend.speech.infrastructure.coordination_grants import (
    coordination_runtime_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_cancellation_confirmation import (
    GatewayCancellationConfirmer,
)
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
    GatewayRejectedError,
)
from speechnexus_backend.speech.infrastructure.gateway_job_cancellation import (
    GatewayJobCancellationStopper,
)
from speechnexus_backend.speech.infrastructure.job_cancellation_reconciliation_postgres import (
    PostgresCancellationReconciliationStore,
)
from speechnexus_backend.speech.infrastructure.job_dispatch_postgres import (
    PostgresDispatchQueue,
    PostgresDispatchStateStore,
    PostgresLeaseSettler,
)

pytestmark = pytest.mark.integration
CANCEL = PREFIX + "/{job_id}/cancellations"
KEY = "synthetic-cancel-key-1"


class _NoJudgment:
    """Stand-in for the terminal judgment: these cases settle or stay pending."""

    def settle(self, job_id: str) -> Judgment:
        return Judgment(settled=False, outcome="unavailable")


def _app(db: JobSandbox, confirmation: Any = None) -> Any:
    from tests.integration.test_public_jobs_http import _settings_for

    return create_app(settings=_settings_for(db), jobs=db.jobs, job_confirmation=confirmation)


class Stopper:
    def __init__(self, state: str) -> None:
        self.state = state
        self.calls = 0

    async def stop(self, job: Any, receipt: Any) -> Any:
        from speechnexus_backend.speech.application.job_cancellation import StopObservation

        self.calls += 1
        return StopObservation(cast(Any, self.state))


async def _create_pending(db: JobSandbox, *, key: str, workspace_id: str | None = None) -> str:
    app = _app(db)
    body: dict[str, Any] = {
        "kind": "tts",
        "model": "tts-quality",
        "input": {"text": "synthetic cancel job"},
        "voice": {"id": "voice-vivian", "revision": "2"},
    }
    if workspace_id is not None:
        body["workspace_id"] = workspace_id
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(PREFIX, json=body, headers={"Idempotency-Key": key})
        assert created.status_code == 202, created.text
    return cast(str, created.json()["id"])


async def _create_running(db: JobSandbox, *, key: str, workspace_id: str | None = None) -> str:
    job_id = await _create_pending(db, key=key, workspace_id=workspace_id)
    db.jobs.advance(job_id, "running")
    return job_id


_CAPACITY_DIGEST = "sha256:" + "a" * 64


def _capacity(db: JobSandbox) -> CancellationCapacity:
    """The release object under test, on a role that may write capacity.

    Lease release needs the coordination-runtime writes. The reference deployment
    grants them to its API identity, and the Job writer identity deliberately does
    not hold them, so the sandbox applies that declaration to its own role instead
    of widening the writer fixture used by every other Job test.
    """
    for grant in coordination_runtime_grants(
        db.schema, speech_role=db.role, gateway_role=db.role + "_unused"
    ):
        if f'"{db.role}"' in grant:
            db.admin.execute(grant)
    return CancellationCapacity(PostgresLeaseSettler(db.pool, timeout_seconds=3).release_sync)


def _seed_reserved_lease(db: JobSandbox, job_id: str) -> None:
    """Give the Job one reserved admission lease holding a slot and an attempt."""
    workspace = db.query("SELECT workspace_id FROM speech_jobs WHERE job_id = %s", (job_id,))[0][
        "workspace_id"
    ]
    suffix = job_id[-12:]
    pool_id, host_id = "pool-" + suffix, "host-" + suffix
    instance_id, stage_id = "instance-" + suffix, "stage-" + suffix
    db.admin.execute(
        "INSERT INTO resource_pools (pool_id, service_class, pool_state) "
        "VALUES (%s, 'realtime', 'active')",
        (pool_id,),
    )
    db.admin.execute(
        "INSERT INTO workspace_quotas (workspace_id, max_attempts, held_attempts, "
        "policy_revision) VALUES (%s, 8, 1, 'policy-test')",
        (workspace,),
    )
    db.admin.execute(
        "INSERT INTO host_nodes (host_node_id, memory_architecture, node_state, "
        "topology_digest, allocatable_unified_physical_memory_bytes, "
        "held_unified_physical_memory_bytes) "
        "VALUES (%s, 'unified_memory', 'active', %s, 100, 1)",
        (host_id, _CAPACITY_DIGEST),
    )
    db.admin.execute(
        "INSERT INTO engine_instances (instance_id, instance_generation, host_node_id, "
        "pool_id, gateway_id, binding_revision_id, manifest_id, approved_template_id, "
        "management_mode, loading_policy, config_digest, instance_state, max_slots, held_slots) "
        "VALUES (%s, 1, %s, %s, 'gateway-test', 'binding-test', 'manifest-test', "
        "'template-test', 'managed', 'on_demand', %s, 'ready', 4, 1)",
        (instance_id, host_id, pool_id, _CAPACITY_DIGEST),
    )
    db.admin.execute(
        "INSERT INTO admission_attempts (operation_id, attempt_id, workspace_id, "
        "binding_revision_id, manifest_id, recipe_digest, policy_revision_id, service_class, "
        "request_digest, required_stage_ids) VALUES (%s, 'attempt-test', %s, 'binding-test', "
        "'manifest-test', %s, 'policy-test', 'realtime', %s, %s)",
        (job_id, workspace, _CAPACITY_DIGEST, _CAPACITY_DIGEST, json.dumps([stage_id])),
    )
    db.admin.execute(
        "INSERT INTO admission_leases (lease_id, operation_id, attempt_id, stage_id, "
        "host_node_id, instance_id, instance_generation, pool_id, gateway_id, fencing_token, "
        "reserved_slots, deadline_at_us, reserved_unified_physical_memory_bytes) VALUES "
        "(%s, %s, 'attempt-test', %s, %s, %s, 1, %s, 'gateway-test', 1, 1, 1, 1)",
        ("lease-" + suffix, job_id, stage_id, host_id, instance_id, pool_id),
    )


def _lease_row(db: JobSandbox, job_id: str) -> dict[str, Any]:
    rows = db.query(
        "SELECT lease_state, cleanup_state FROM admission_leases WHERE operation_id = %s",
        (job_id,),
    )
    assert len(rows) == 1, rows
    return rows[0]


def _held_rows(db: JobSandbox) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    return (
        db.query("SELECT held_slots FROM engine_instances"),
        db.query("SELECT held_attempts FROM workspace_quotas"),
    )


def _lease_ids(db: JobSandbox, job_id: str) -> list[str]:
    rows = db.query("SELECT lease_id FROM admission_leases WHERE operation_id = %s", (job_id,))
    return [cast(str, row["lease_id"]) for row in rows]


async def test_cancel_accepted_before_submit_returns_the_lease_at_acceptance(
    jobs_db: JobSandbox,
) -> None:
    """#1235 (a): acceptance proves "never submitted" under the Job row lock and releases.

    The proof and the commit are one transaction: the canonical Job row is locked, the
    dispatch disposition is closed to ``cancelled``, the fence is written, and only then
    the lease of the operation is returned. Nothing in this Job's lifetime could have
    reached the gateway, so there is no stop to observe and no reason to hold the slot
    until the lease deadline.

    Injection that must turn this red: the same assertions on a Job that carries a
    ``submit_intents`` row -- see
    ``test_cancel_keeps_the_lease_when_a_submit_intent_exists``, which fails the moment
    the store stops proving the absence of that row.
    """
    job_id = await _create_pending(jobs_db, key="synthetic-unsubmitted-create-1")
    _seed_reserved_lease(jobs_db, job_id)
    assert _lease_row(jobs_db, job_id) == {"lease_state": "reserved", "cleanup_state": "pending"}
    assert _held_rows(jobs_db) == ([{"held_slots": 1}], [{"held_attempts": 1}])
    stopper = Stopper("unknown")
    app = _app(
        jobs_db,
        JobCancellationService(jobs_db.jobs, stopper, _capacity(jobs_db)),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cancelled = await client.post(
            CANCEL.format(job_id=job_id), headers={"Idempotency-Key": "synthetic-unsubmitted-key"}
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        assert cancelled.json()["accepted"] is True
    # No stop was attempted: the capacity came back from acceptance, not confirmation.
    assert stopper.calls == 0
    assert _lease_row(jobs_db, job_id) == {"lease_state": "released", "cleanup_state": "complete"}
    assert jobs_db.query(
        "SELECT budget_released_at_us IS NOT NULL AS released "
        "FROM admission_leases WHERE operation_id = %s",
        (job_id,),
    ) == [{"released": True}]
    assert _held_rows(jobs_db) == ([{"held_slots": 0}], [{"held_attempts": 0}])


async def test_cancel_keeps_the_lease_once_a_claim_exists(jobs_db: JobSandbox) -> None:
    """#1235 (a) 的反例: 一旦认领发生过, 就必须保留租约.

    A committed claim means the dispatcher may have marked the Job running, written the
    submit intent and submitted: an execution can exist that only a verified stop can
    close. Releasing here would hand back the slots and attempt quota of a live
    execution, which is exactly the failure the criterion guards.

    Two independent authorities keep it: the acceptance transaction's proof (reported as
    ``never_submitted_operation_id``) and the release predicate, which re-reads the
    intent under the lease lock. The proof is asserted first; then the same Job goes
    through the HTTP route, where the replay skips release entirely and the lease stays.

    Injection that must turn this red: ``and _never_submitted(...)`` replaced by a
    constant in the store -- the direct call below then reports an operation id and the
    first assertion fails (the lease still stays reserved, because the release predicate
    refuses it too).
    """
    job_id = await _create_pending(jobs_db, key="synthetic-claimed-create-1")
    _seed_reserved_lease(jobs_db, job_id)
    # The claim's own commit: the dispatcher CAS-es the disposition to `claimed` before it
    # can mark the Job running or write the intent whose execution would need a stop.
    jobs_db.admin.execute(
        "UPDATE coordination_jobs SET job_state = %s WHERE job_id = %s", ("claimed", job_id)
    )
    view = jobs_db.jobs.cancel(job_id, request_id="request-claimed-1", idempotency_key=None)
    assert view.never_submitted_operation_id is None
    assert view.job is not None and view.job.state == "cancelled"
    app = _app(
        jobs_db,
        JobCancellationService(jobs_db.jobs, Stopper("unknown"), _capacity(jobs_db)),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cancelled = await client.post(
            CANCEL.format(job_id=job_id), headers={"Idempotency-Key": "synthetic-claimed-key"}
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
    # The accepted cancellation is durable, but capacity stays reserved: only a verified
    # stop may return it, and nothing here observed one.
    assert _lease_row(jobs_db, job_id) == {"lease_state": "reserved", "cleanup_state": "pending"}
    assert jobs_db.query(
        "SELECT budget_released_at_us IS NULL AS held FROM admission_leases "
        "WHERE operation_id = %s",
        (job_id,),
    ) == [{"held": True}]
    assert _held_rows(jobs_db) == ([{"held_slots": 1}], [{"held_attempts": 1}])


async def test_cancel_accepts_once_replays_and_rejects_key_reuse(jobs_db: JobSandbox) -> None:
    job_id = await _create_running(jobs_db, key="synthetic-cancel-create-1")
    app = _app(jobs_db)
    url = CANCEL.format(job_id=job_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post(url, headers={"Idempotency-Key": KEY})
        assert first.status_code == 202, first.text
        assert first.headers["Retry-After"] == "1"
        receipt = first.json()
        assert receipt == {
            "job_id": job_id,
            "accepted": True,
            "status": "cancelling",
            "cleanup_state": "pending",
            "cancellation_requested_at": receipt["cancellation_requested_at"],
            "operations": [],
        }
        assert jobs_db.query("SELECT state FROM speech_jobs WHERE job_id = %s", (job_id,)) == [
            {"state": "cancelling"}
        ]
        assert jobs_db.query(
            "SELECT state FROM speech_job_events WHERE job_id = %s ORDER BY event_seq",
            (job_id,),
        ) == [{"state": "pending"}, {"state": "running"}, {"state": "cancelling"}]
        assert jobs_db.count("speech_job_cancellations") == 1
        assert jobs_db.query(
            "SELECT f.job_id, f.accepted_at_us = c.requested_at_us AS same, "
            "f.request_id = c.request_id AS request_same "
            "FROM speech_job_cancellation_fences AS f "
            "JOIN speech_job_cancellations AS c ON c.job_id = f.job_id "
            "WHERE f.job_id = %s",
            (job_id,),
        ) == [{"job_id": job_id, "same": True, "request_same": True}]

        replay = await client.post(url, headers={"Idempotency-Key": KEY})
        assert replay.status_code == 202, replay.text
        assert replay.json() == receipt
        other_key = await client.post(url, headers={"Idempotency-Key": "synthetic-cancel-key-2"})
        assert other_key.status_code == 202, other_key.text
        assert other_key.json() == receipt
        assert jobs_db.count("speech_job_cancellations") == 1

        job = await client.get(PREFIX + "/" + job_id)
        assert job.status_code == 200, job.text
        assert job.json()["status"] == "cancelling"
        assert job.json()["cleanup_state"] == "pending"

    other = await _create_running(jobs_db, key="synthetic-cancel-create-2")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        conflict = await client.post(CANCEL.format(job_id=other), headers={"Idempotency-Key": KEY})
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["error"]["code"] == "idempotency_conflict"
    assert jobs_db.query("SELECT state FROM speech_jobs WHERE job_id = %s", (other,)) == [
        {"state": "running"}
    ]


def test_concurrent_cancel_persists_one_receipt(jobs_db: JobSandbox) -> None:
    job_id = asyncio.run(_create_running(jobs_db, key="synthetic-cancel-create-3"))

    def invoke(key: str) -> Any:
        return jobs_db.jobs.cancel(job_id, request_id="req-" + key, idempotency_key=key)

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(invoke, ("synthetic-concurrent-a", "synthetic-concurrent-b")))
    assert {outcome.accepted_now for outcome in outcomes} == {True, False}
    assert len({outcome.receipt.requested_at_us for outcome in outcomes}) == 1
    assert {outcome.job.state for outcome in outcomes} == {"cancelling"}
    assert jobs_db.count("speech_job_cancellations") == 1
    assert jobs_db.query(
        "SELECT count(*) AS n FROM speech_job_events WHERE job_id = %s AND state = 'cancelling'",
        (job_id,),
    ) == [{"n": 1}]


async def test_terminal_job_returns_its_receipt_without_reviving(jobs_db: JobSandbox) -> None:
    job_id = await _create_running(jobs_db, key="synthetic-cancel-create-4")
    jobs_db.jobs.advance(
        job_id,
        "succeeded",
        result_json='{"kind":"tts","audio_artifact_id":"artifact-synthetic","receipt_id":"receipt-synthetic"}',
    )
    app = _app(jobs_db)
    url = CANCEL.format(job_id=job_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        terminal = await client.post(url, headers={"Idempotency-Key": "synthetic-terminal-key"})
        assert terminal.status_code == 200, terminal.text
        assert terminal.json()["accepted"] is False
        assert terminal.json()["status"] == "succeeded"
        assert terminal.json()["cleanup_state"] == "complete"
        replay = await client.post(url, headers={"Idempotency-Key": "synthetic-terminal-key"})
        assert replay.status_code == 200, replay.text
        assert replay.json() == terminal.json()
    assert jobs_db.query("SELECT state FROM speech_jobs WHERE job_id = %s", (job_id,)) == [
        {"state": "succeeded"}
    ]
    assert jobs_db.count("speech_job_cancellations") == 1
    assert jobs_db.count("speech_job_cancellation_fences") == 0


async def test_cleanup_pending_terminal_is_not_reported_cancelled(jobs_db: JobSandbox) -> None:
    job_id = await _create_running(jobs_db, key="synthetic-cancel-create-5")
    jobs_db.jobs.advance(job_id, "failed", error_code="cancellation_unconfirmed")
    app = _app(jobs_db)
    url = CANCEL.format(job_id=job_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        rejected = await client.post(url, headers={"Idempotency-Key": "synthetic-cleanup-key"})
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["error"]["code"] == "execution_cleanup_pending"
    row = jobs_db.query(
        "SELECT state, error_code, status_version FROM speech_jobs WHERE job_id = %s", (job_id,)
    )[0]
    assert row == {
        "state": "failed",
        "error_code": "cancellation_unconfirmed",
        "status_version": 3,
    }
    assert jobs_db.count("speech_job_cancellations") == 0


async def test_pending_job_can_be_cancelled_without_an_execution(jobs_db: JobSandbox) -> None:
    app = _app(jobs_db)
    body = {
        "kind": "tts",
        "model": "tts-quality",
        "input": {"text": "synthetic pending cancel"},
        "voice": {"id": "voice-vivian", "revision": "2"},
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            PREFIX, json=body, headers={"Idempotency-Key": "synthetic-pending-create"}
        )
        job_id = cast(str, created.json()["id"])
        cancelled = await client.post(
            CANCEL.format(job_id=job_id), headers={"Idempotency-Key": "synthetic-pending-key"}
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        assert cancelled.json()["cleanup_state"] == "complete"
        assert cancelled.json()["accepted"] is True
        replay = await client.post(
            CANCEL.format(job_id=job_id), headers={"Idempotency-Key": "synthetic-pending-key"}
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == cancelled.json()
    assert jobs_db.count("speech_job_cancellations") == 1
    assert jobs_db.query(
        "SELECT f.job_id, f.accepted_at_us = c.requested_at_us AS same, "
        "f.request_id = c.request_id AS request_same "
        "FROM speech_job_cancellation_fences AS f "
        "JOIN speech_job_cancellations AS c ON c.job_id = f.job_id "
        "WHERE f.job_id = %s",
        (job_id,),
    ) == [{"job_id": job_id, "same": True, "request_same": True}]


async def test_verified_stop_settles_cancelled(jobs_db: JobSandbox) -> None:
    job_id = await _create_running(jobs_db, key="synthetic-cancel-create-6")
    _seed_reserved_lease(jobs_db, job_id)
    assert _lease_row(jobs_db, job_id) == {"lease_state": "reserved", "cleanup_state": "pending"}
    assert _held_rows(jobs_db) == ([{"held_slots": 1}], [{"held_attempts": 1}])
    stopper = Stopper("stopped")
    app = _app(
        jobs_db,
        JobCancellationService(jobs_db.jobs, stopper, _capacity(jobs_db)),
    )
    url = CANCEL.format(job_id=job_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cancelled = await client.post(url, headers={"Idempotency-Key": "synthetic-stopped-key"})
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        assert cancelled.json()["cleanup_state"] == "complete"
        assert cancelled.json()["accepted"] is True
        again = await client.post(url, headers={"Idempotency-Key": "synthetic-stopped-key"})
        assert again.status_code == 200, again.text
        assert again.json() == cancelled.json()
        job = await client.get(PREFIX + "/" + job_id)
        assert job.json()["status"] == "cancelled"
    assert stopper.calls == 1
    assert jobs_db.query(
        "SELECT state, status_version FROM speech_jobs WHERE job_id = %s", (job_id,)
    ) == [{"state": "cancelled", "status_version": 4}]
    assert jobs_db.query(
        "SELECT state FROM speech_job_events WHERE job_id = %s ORDER BY event_seq", (job_id,)
    ) == [
        {"state": "pending"},
        {"state": "running"},
        {"state": "cancelling"},
        {"state": "cancelled"},
    ]
    assert jobs_db.count("speech_job_cancellations") == 1
    # The verified stop returned capacity in the same confirmation: no worker and
    # no deferred reconciliation is needed for this Job.
    assert _lease_row(jobs_db, job_id) == {"lease_state": "released", "cleanup_state": "complete"}
    assert jobs_db.query(
        "SELECT budget_released_at_us IS NOT NULL AS released "
        "FROM admission_leases WHERE operation_id = %s",
        (job_id,),
    ) == [{"released": True}]
    assert _held_rows(jobs_db) == ([{"held_slots": 0}], [{"held_attempts": 0}])


async def test_a_refused_release_keeps_the_cancelled_job_and_retries_later(
    jobs_db: JobSandbox, caplog: pytest.LogCaptureFixture
) -> None:
    """A capacity failure must not undo the confirmed cancellation or answer 5xx."""
    job_id = await _create_running(jobs_db, key="synthetic-cancel-create-7")
    _seed_reserved_lease(jobs_db, job_id)
    real = _capacity(jobs_db)
    attempts: list[str] = []

    def refused_once(target: str) -> bool:
        attempts.append(target)
        if len(attempts) == 1:
            raise RuntimeError("synthetic lease release refusal")
        return real.release(target)

    refusal = CancellationCapacity(refused_once)
    app = _app(
        jobs_db,
        JobCancellationService(jobs_db.jobs, Stopper("stopped"), refusal),
    )
    url = CANCEL.format(job_id=job_id)
    with caplog.at_level(logging.WARNING):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            cancelled = await client.post(url, headers={"Idempotency-Key": "synthetic-refused-key"})
            # The terminal state is committed, so a refused release cannot become a
            # server error or make the route report cleanup as still pending.
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["status"] == "cancelled"
            assert cancelled.json()["cleanup_state"] == "complete"
    # A silent failure would look like a completed cancellation forever; the
    # warning with the traceback is the only operator signal on this path.
    capacity_warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.getMessage().startswith("cancellation capacity release")
    ]
    assert [record.getMessage() for record in capacity_warnings] == [
        "cancellation capacity release raised"
    ]
    assert getattr(capacity_warnings[0], "job_id", None) == job_id
    assert capacity_warnings[0].exc_info is not None
    assert jobs_db.query(
        "SELECT state, status_version FROM speech_jobs WHERE job_id = %s", (job_id,)
    ) == [{"state": "cancelled", "status_version": 4}]
    assert _lease_row(jobs_db, job_id) == {"lease_state": "reserved", "cleanup_state": "pending"}
    assert _held_rows(jobs_db) == ([{"held_slots": 1}], [{"held_attempts": 1}])
    assert attempts == [job_id]

    # The reserved lease is the durable retry marker: the reconciliation port
    # retries the same shared release and converges on the next pass.
    settlement = _PublicJobsSettlement(jobs_db.jobs, refusal)
    assert settlement.settle_cancelled(job_id) is True
    assert attempts == [job_id, job_id]
    assert _lease_row(jobs_db, job_id) == {"lease_state": "released", "cleanup_state": "complete"}
    assert _held_rows(jobs_db) == ([{"held_slots": 0}], [{"held_attempts": 0}])


async def test_confirm_and_reconciliation_settlement_share_one_release_function(
    jobs_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _create_running(jobs_db, key="synthetic-cancel-create-8")
    _seed_reserved_lease(jobs_db, job_id)
    capacity = _capacity(jobs_db)
    calls: list[str] = []
    original = CancellationCapacity.release

    def recording(self: CancellationCapacity, target: str) -> bool:
        calls.append(target)
        return original(self, target)

    # One patch of the shared method is visible to both entry points only because
    # both hold the same object; a private copy in either path would miss here.
    monkeypatch.setattr(CancellationCapacity, "release", recording)
    app = _app(
        jobs_db,
        JobCancellationService(jobs_db.jobs, Stopper("stopped"), capacity),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cancelled = await client.post(
            CANCEL.format(job_id=job_id), headers={"Idempotency-Key": "synthetic-shared-key"}
        )
        assert cancelled.status_code == 200, cancelled.text
    assert calls == [job_id]

    assert _PublicJobsSettlement(jobs_db.jobs, capacity).settle_cancelled(job_id) is True
    assert calls == [job_id, job_id]


async def test_the_composed_app_returns_capacity_without_an_injected_confirmation(
    jobs_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lifespan-assembled confirmation must carry the release port itself."""
    job_id = await _create_running(jobs_db, key="synthetic-cancel-create-9")
    _seed_reserved_lease(jobs_db, job_id)
    # The reference deployment releases under its API identity, which is not the
    # Job writer; a separate sandbox role keeps that split honest.
    role = "sn_api_" + jobs_db.schema[-12:]
    jobs_db.admin.execute(f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{PASSWORD}'")
    try:
        for grant in coordination_runtime_grants(
            jobs_db.schema, speech_role=role, gateway_role=role + "_unused"
        ):
            if f'"{role}"' in grant:
                jobs_db.admin.execute(grant)
        settings = _settings_for(jobs_db).model_copy(
            update={
                "database_url": SecretStr(make_conninfo(jobs_db.url, user=role, password=PASSWORD)),
                "execution_gateway_base_url": "http://gateway.invalid",
                "execution_gateway_component_credential": SecretStr("synthetic-credential"),
            }
        )

        async def stopped(*args: Any, **kwargs: Any) -> StopObservation:
            return StopObservation("stopped")

        # Only the gateway answer is faked; the app must assemble the rest itself.
        monkeypatch.setattr(GatewayJobCancellationStopper, "stop", stopped)
        app = create_app(settings=settings)
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        ):
            cancelled = await client.post(
                CANCEL.format(job_id=job_id),
                headers={"Idempotency-Key": "synthetic-composed-key"},
            )
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["status"] == "cancelled"
    finally:
        jobs_db.admin.execute(f'DROP OWNED BY "{role}"')
        jobs_db.admin.execute(f'DROP ROLE IF EXISTS "{role}"')
    assert _lease_row(jobs_db, job_id) == {"lease_state": "released", "cleanup_state": "complete"}
    assert _held_rows(jobs_db) == ([{"held_slots": 0}], [{"held_attempts": 0}])


async def test_a_split_capacity_database_is_rejected_at_startup(
    jobs_db: JobSandbox,
) -> None:
    """A release on another database would answer True without touching the lease."""
    database = "sn_split_" + jobs_db.schema[-12:]
    jobs_db.admin.execute(f'CREATE DATABASE "{database}"')
    try:
        settings = _settings_for(jobs_db).model_copy(
            update={"database_url": SecretStr(make_conninfo(jobs_db.url, dbname=database))}
        )
        app = create_app(settings=settings)
        with pytest.raises(ValueError, match="must connect to the same database"):
            async with app.router.lifespan_context(app):
                pass
    finally:
        jobs_db.admin.execute(f'DROP DATABASE IF EXISTS "{database}"')


async def test_unconfirmed_or_missing_execution_stays_cleanup_pending(
    jobs_db: JobSandbox,
) -> None:
    released: list[str] = []

    def record(job_id: str) -> bool:
        released.append(job_id)
        return True

    capacity = CancellationCapacity(record)
    for index, state in enumerate(("unconfirmed", "not_found", "failed")):
        job_id = await _create_running(jobs_db, key=f"synthetic-cancel-unconfirmed-{index}")
        app = _app(jobs_db, JobCancellationService(jobs_db.jobs, Stopper(state), capacity))
        url = CANCEL.format(job_id=job_id)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            pending = await client.post(
                url, headers={"Idempotency-Key": f"synthetic-unconfirmed-key-{index}"}
            )
            assert pending.status_code == 202, pending.text
            assert pending.json()["status"] == "cancelling"
            assert pending.json()["cleanup_state"] == "pending"
            assert pending.json()["accepted"] is True
        assert jobs_db.query("SELECT state FROM speech_jobs WHERE job_id = %s", (job_id,)) == [
            {"state": "cancelling"}
        ]
    # Nothing was stopped or settled, so capacity was never returned.
    assert released == []


async def test_accepted_cancellation_reconciles_from_no_execution_and_restart_converges(
    jobs_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _create_running(jobs_db, key="synthetic-e2e-create-1")
    app = _app(jobs_db)
    url = CANCEL.format(job_id=job_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        accepted = await client.post(url, headers={"Idempotency-Key": "synthetic-e2e-key-1"})
        assert accepted.status_code == 202, accepted.text
    assert jobs_db.count("speech_job_cancellations") == 1
    assert jobs_db.count("speech_job_cancellation_fences") == 1

    submit_id = submit_intent_identity(job_id)
    document = {
        "submit_intent_id": submit_id,
        "operation_id": job_id,
        "attempt_id": job_id + "-a1",
        "execution_state": "failed",
        "cleanup_state": "not_required",
        "error_code": "gateway_barrier_fenced",
        "stop_evidence_kind": "none",
        "dispatched_at": None,
        "engine_request_id": None,
    }

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def query_document(self, submit_intent_id: str) -> dict[str, Any]:
            assert submit_intent_id == submit_id
            return document

    monkeypatch.setattr(
        GatewayExecutionClient,
        "from_settings",
        classmethod(lambda cls, settings: Client()),
    )

    class Settlement:
        def settle_cancelled(self, target: str) -> bool:
            current = jobs_db.jobs.get(target)
            if current.state == "cancelled":
                return True
            if current.state != "cancelling":
                return False
            return (
                jobs_db.jobs.settle_cancelled(target, expected_version=current.status_version).state
                == "cancelled"
            )

    confirmer = GatewayCancellationConfirmer(cast(Any, object()), Settlement())
    reconciler = JobCancellationReconciler(
        store=PostgresCancellationReconciliationStore(jobs_db.pool),
        confirmer=confirmer,
        unconfirmed=_NoJudgment(),
        min_age_seconds=0,
        max_attempts=3,
    )
    batch = await reconciler.run_once(now_us=time.time_ns() // 1_000 + 1_000_000)
    assert batch.claimed == 1 and batch.settled == 1
    assert jobs_db.query("SELECT state FROM speech_jobs WHERE job_id = %s", (job_id,)) == [
        {"state": "cancelled"}
    ]

    restarted = JobCancellationReconciler(
        store=PostgresCancellationReconciliationStore(jobs_db.pool),
        confirmer=confirmer,
        unconfirmed=_NoJudgment(),
        min_age_seconds=0,
        max_attempts=3,
    )
    assert (await restarted.run_once(now_us=time.time_ns() // 1_000 + 2_000_000)).claimed == 0
    assert jobs_db.query("SELECT state FROM speech_jobs WHERE job_id = %s", (job_id,)) == [
        {"state": "cancelled"}
    ]


class _Planner:
    async def plan(self, job: Any, submit_intent_id: str) -> ExecutionSubmission:
        return ExecutionSubmission(
            submit_intent_id,
            {
                "submit_intent_id": submit_intent_id,
                "lease_id": "lease-synthetic",
                "operation_id": job.job_id,
                "attempt_id": job.job_id + "-a1",
                "stage_id": "stage-synthetic",
                "workspace_id": job.workspace_id,
                "pool_id": "tts-batch",
                "host_node_id": "node-synthetic",
                "gateway_id": "gateway-synthetic",
                "instance_id": "instance-synthetic",
                "instance_generation": 1,
                "binding_revision_id": "binding-rev-2",
                "policy_revision_id": "policy-rev-1",
                "voice_revision_id": "voice-rev-4",
                "fencing_token": 1,
                "command_digest": "sha256:" + "a" * 64,
                "deadline_at": "2030-01-01T00:00:00Z",
                "max_output_audio_ms": 2000,
                "sample_rate_hz": 24000,
            },
        )


class _FailingPlanner(_Planner):
    async def plan(self, job: Any, submit_intent_id: str) -> ExecutionSubmission:
        raise DispatchRequestUnavailableError


class _NoopPublisher:
    async def publish(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a refused submit must never publish")


class _NoGatewayCalls:
    async def query(self, submit_intent_id: str) -> Any:
        raise AssertionError("cancellation before submit must not query the gateway")

    async def submit(self, submission: Any) -> Any:
        raise AssertionError("cancellation before submit must not submit")

    async def result_receipt(self, submit_intent_id: str, *, audio: bool) -> Any:
        raise AssertionError("cancellation before submit must not publish")


class _CancelAfterMarkRunning(PostgresDispatchStateStore):
    def __init__(self, pool: Any, jobs: Any) -> None:
        super().__init__(pool)
        self._jobs = jobs

    async def mark_running(self, job: Any) -> Any:
        running = await super().mark_running(job)
        self._jobs.cancel(
            job.job_id,
            request_id="req-cancel-before-submit",
            idempotency_key=None,
        )
        return running


@pytest.mark.parametrize("exit_mode", ("after_mark_running", "planner_failure", "should_stop"))
async def test_cancellation_before_submit_converges(
    jobs_db: JobSandbox, monkeypatch: pytest.MonkeyPatch, exit_mode: str
) -> None:
    job_id = await _create_pending(jobs_db, key="synthetic-before-submit-create")
    state = (
        PostgresDispatchStateStore(jobs_db.pool)
        if exit_mode == "should_stop"
        else _CancelAfterMarkRunning(jobs_db.pool, jobs_db.jobs)
    )
    dispatcher = JobDispatcher(
        PostgresDispatchQueue(jobs_db.pool),
        state,
        _FailingPlanner() if exit_mode == "planner_failure" else _Planner(),
        _NoGatewayCalls(),
        _NoopPublisher(),
        limits=DispatchLimits(poll_seconds=0.01, job_timeout_seconds=600, lease_ms=30_000),
    )
    stop_calls = 0

    def should_stop() -> bool:
        nonlocal stop_calls
        stop_calls += 1
        if stop_calls == 1:
            return False
        jobs_db.jobs.cancel(
            job_id,
            request_id="req-cancel-at-stop",
            idempotency_key=None,
        )
        return True

    batch = await dispatcher.run_once(
        "worker-a", should_stop=should_stop if exit_mode == "should_stop" else None
    )

    assert batch.claimed == 1
    if exit_mode == "should_stop":
        assert batch.deferred == 1
    else:
        assert batch.lease_lost == 1
    assert jobs_db.query("SELECT state FROM speech_jobs WHERE job_id = %s", (job_id,)) == [
        {"state": "cancelling"}
    ]
    assert jobs_db.count("speech_job_cancellation_not_submitted") == 1
    await state.record_cancellation_not_submitted(job_id, observer="worker-b")
    assert jobs_db.query(
        "SELECT observer FROM speech_job_cancellation_not_submitted WHERE job_id = %s",
        (job_id,),
    ) == [{"observer": "worker-a"}]

    class MissingClient:
        async def __aenter__(self) -> MissingClient:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def query_document(self, submit_intent_id: str) -> dict[str, Any]:
            raise GatewayRejectedError(
                "missing",
                request_may_have_run=False,
                status_code=404,
                gateway_code="control_execution_not_found",
            )

    monkeypatch.setattr(
        GatewayExecutionClient,
        "from_settings",
        classmethod(lambda cls, settings: MissingClient()),
    )

    class Settlement:
        def settle_cancelled(self, target: str) -> bool:
            current = jobs_db.jobs.get(target)
            if current.state == "cancelled":
                return True
            if current.state != "cancelling":
                return False
            return (
                jobs_db.jobs.settle_cancelled(target, expected_version=current.status_version).state
                == "cancelled"
            )

    reconciler = JobCancellationReconciler(
        store=PostgresCancellationReconciliationStore(jobs_db.pool),
        confirmer=GatewayCancellationConfirmer(cast(Any, object()), Settlement()),
        unconfirmed=_NoJudgment(),
        min_age_seconds=0,
        max_attempts=3,
    )
    result = await reconciler.run_once(now_us=time.time_ns() // 1_000 + 1_000_000)

    assert result.claimed == 1 and result.settled == 1
    assert jobs_db.query("SELECT state FROM speech_jobs WHERE job_id = %s", (job_id,)) == [
        {"state": "cancelled"}
    ]
    assert jobs_db.count("speech_job_cancellation_fences") == 1


async def test_composed_runtime_settles_and_restart_converges(
    jobs_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _create_running(jobs_db, key="synthetic-runtime-create-1")
    app = _app(jobs_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        accepted = await client.post(
            CANCEL.format(job_id=job_id), headers={"Idempotency-Key": "synthetic-runtime-key-1"}
        )
        assert accepted.status_code == 202, accepted.text

    submit_id = submit_intent_identity(job_id)
    document = {
        "submit_intent_id": submit_id,
        "operation_id": job_id,
        "attempt_id": job_id + "-a1",
        "execution_state": "failed",
        "cleanup_state": "not_required",
        "error_code": "gateway_barrier_fenced",
        "stop_evidence_kind": "none",
        "dispatched_at": None,
        "engine_request_id": None,
    }

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def query_document(self, target: str) -> dict[str, Any]:
            assert target == submit_id
            return document

    monkeypatch.setattr(
        GatewayExecutionClient,
        "from_settings",
        classmethod(lambda cls, settings: Client()),
    )
    # The runtime settles and then returns capacity through the same lease
    # service the dispatcher uses; production grants that to the shared runtime
    # role. Apply only that role's half of the coordination set.
    for grant in coordination_runtime_grants(
        jobs_db.schema,
        speech_role=jobs_db.role,
        gateway_role=jobs_db.role + "_unused",
    ):
        if f'"{jobs_db.role}"' in grant:
            jobs_db.admin.execute(grant)
    settings = JobCancellationSettings(
        enabled=True,
        database_url=make_conninfo(jobs_db.url, user=jobs_db.role, password=PASSWORD),
        database_schema=jobs_db.schema,
        gateway_base_url="http://127.0.0.1:8010",
        gateway_credential="synthetic-token-0001",
        interval_seconds=1,
        min_age_seconds=0,
        max_attempts=3,
    )
    runtime = JobCancellationRuntime(settings)
    await runtime.open()
    try:
        batch = await runtime.run_once()
    finally:
        await runtime.close()
    assert batch.claimed == 1 and batch.settled == 1
    assert jobs_db.query("SELECT state FROM speech_jobs WHERE job_id = %s", (job_id,)) == [
        {"state": "cancelled"}
    ]

    restarted = JobCancellationRuntime(settings)
    await restarted.open()
    try:
        second = await restarted.run_once()
    finally:
        await restarted.close()
    assert second.claimed == 0


async def test_workspace_scope_rejects_foreign_job_and_isolates_keys(
    jobs_db: JobSandbox,
) -> None:
    jobs_db.admin.execute(
        "INSERT INTO speech_workspaces "
        "(workspace_id, display_name, workspace_state, created_at_us) "
        "VALUES ('workspace-other', 'Synthetic other', 'active', 1)"
    )
    first = await _create_running(jobs_db, key="synthetic-workspace-create-1")
    second = await _create_running(
        jobs_db, key="synthetic-workspace-create-2", workspace_id="workspace-other"
    )
    with pytest.raises(PublicJobNotFoundError):
        jobs_db.jobs.cancel(
            first,
            workspace_id="workspace-other",
            request_id="req-foreign",
            idempotency_key="synthetic-foreign-key",
        )
    accepted = jobs_db.jobs.cancel(
        first, request_id="req-first", idempotency_key="synthetic-shared-key"
    )
    other = jobs_db.jobs.cancel(
        second, request_id="req-second", idempotency_key="synthetic-shared-key"
    )
    assert accepted.job.job_id == first
    assert other.job.job_id == second
    assert accepted.receipt.job_id != other.receipt.job_id
    assert jobs_db.count("speech_job_cancellations") == 2


async def test_unknown_and_foreign_job_are_not_found(jobs_db: JobSandbox) -> None:
    app = _app(jobs_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        missing = await client.post(
            CANCEL.format(job_id="job-00000000000000000000000000000000"),
            headers={"Idempotency-Key": "synthetic-missing-key"},
        )
        assert missing.status_code == 404, missing.text
        assert missing.json()["error"]["code"] == "job_not_found"
        invalid = await client.post(
            CANCEL.format(job_id="NOT_VALID"), headers={"Idempotency-Key": "synthetic-invalid-key"}
        )
        assert invalid.status_code == 404, invalid.text
        bad_key = await client.post(
            CANCEL.format(job_id="job-00000000000000000000000000000000"),
            headers={"Idempotency-Key": "short"},
        )
        assert bad_key.status_code == 400, bad_key.text


def test_cleanup_pending_error_is_typed(jobs_db: JobSandbox) -> None:
    # The application-level guard is the same one the route maps to 409.
    assert issubclass(JobCleanupPendingError, RuntimeError)
    assert issubclass(IdempotencyConflictError, RuntimeError)


def _seed_second_lease(db: JobSandbox, job_id: str) -> str:
    """A retry attempt of the same operation: its own lease and submit intent."""
    first = db.query("SELECT * FROM admission_leases WHERE operation_id = %s", (job_id,))[0]
    lease_id = "lease-retry-" + job_id[-8:]
    db.admin.execute(
        "INSERT INTO admission_leases (lease_id, operation_id, attempt_id, stage_id, "
        "host_node_id, instance_id, instance_generation, pool_id, gateway_id, fencing_token, "
        "reserved_slots, deadline_at_us, reserved_unified_physical_memory_bytes) VALUES "
        "(%s, %s, %s, %s, %s, %s, %s, %s, %s, 2, 1, %s, 0)",
        (
            lease_id,
            job_id,
            first["attempt_id"],
            "stage-retry-" + job_id[-8:],
            first["host_node_id"],
            first["instance_id"],
            first["instance_generation"],
            first["pool_id"],
            first["gateway_id"],
            first["deadline_at_us"],
        ),
    )
    return lease_id


def _seed_submit_intent(
    db: JobSandbox,
    job_id: str,
    *,
    dispatched: bool,
    execution_state: str = "failed",
    cleanup_state: str = "not_required",
    submit_id: str | None = None,
    lease_id: str | None = None,
) -> str:
    """The coordinator's own "did this submission ever leave" row.

    ``submit_intents`` is written before dispatch, so ``failed`` /
    ``not_required`` with no ``dispatched_at_us`` is the durable fact that nothing
    reached the gateway. ``dispatched=True`` records the opposite: it may really be
    running and only a verified stop may return its lease.
    """
    lease_id = lease_id or _lease_ids(db, job_id)[0]
    attempt = db.query(
        "SELECT attempt_id FROM admission_leases WHERE operation_id = %s", (job_id,)
    )[0]["attempt_id"]
    identity = submit_id or submit_intent_identity(job_id)
    now_us = time.time_ns() // 1_000
    db.admin.execute(
        "INSERT INTO submit_intents (submit_intent_id, lease_id, operation_id, attempt_id, "
        "command_digest, request_digest, request_document, deadline_at_us, recorded_at_us, "
        "updated_at_us, execution_state, cleanup_state, dispatched_at_us) "
        "VALUES (%s, %s, %s, %s, %s, %s, '{}', %s, %s, %s, %s, %s, %s)",
        (
            identity,
            lease_id,
            job_id,
            attempt,
            _CAPACITY_DIGEST,
            _CAPACITY_DIGEST,
            now_us,
            now_us,
            now_us,
            execution_state,
            cleanup_state,
            now_us if dispatched else None,
        ),
    )
    return identity


async def _accept_cancellation_with_claim(db: JobSandbox, job_id: str) -> None:
    """Accept a real cancellation on a Job whose dispatch claim is committed.

    The fence row comes from the product route (that is what the reconciler claims),
    and the committed claim is what keeps the lease at acceptance -- otherwise the
    acceptance-time never-submitted proof would return it before this test starts.
    """
    db.admin.execute(
        "UPDATE coordination_jobs SET job_state = 'claimed' WHERE job_id = %s", (job_id,)
    )
    app = _app(db, JobCancellationService(db.jobs, Stopper("unknown"), _capacity(db)))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        accepted = await client.post(
            CANCEL.format(job_id=job_id),
            headers={"Idempotency-Key": "synthetic-key-" + job_id[-10:]},
        )
        assert accepted.status_code == 202, accepted.text
        assert accepted.json()["status"] == "cancelling", accepted.text
    assert _lease_row(db, job_id) == {"lease_state": "reserved", "cleanup_state": "pending"}


class _RecordingConfirmer:
    """Records what the reconciler decided to ask, then answers like the gateway."""

    def __init__(self, db: JobSandbox, settlement: Any, *, outcome: str = "pending") -> None:
        self._db = db
        self._settlement = settlement
        self._outcome = outcome
        self.calls: list[bool] = []

    async def confirm(self, job_id: str, *, not_submitted: bool = False) -> Any:
        from speechnexus_backend.speech.application.job_cancellation_reconciliation import (
            Confirmation,
        )

        self.calls.append(not_submitted)
        if not_submitted:
            return (
                Confirmation("settled")
                if self._settlement.settle_cancelled(job_id)
                else Confirmation("pending")
            )
        return Confirmation(cast(Any, self._outcome))


async def test_reconciliation_settles_a_claim_whose_submit_never_left(
    jobs_db: JobSandbox,
) -> None:
    """#1248 shape 3: a claim whose submission never left may return its lease.

    The Job is ``cancelling`` (accepted, not settled) and the claim happened, so the
    acceptance-time proof does not apply. The coordinator's ``submit_intents`` row is
    the newer fact: ``failed`` / ``not_required`` and no ``dispatched_at_us`` means no
    execution exists, so the reconciler feeds the confirmer's single
    ``not_submitted`` input and the shared release port returns the slot.

    Injection that must turn this red: dropping ``not_dispatched_at_us`` from the
    candidate (or from the ``not_submitted`` expression) -- the confirmer then sees
    ``not_submitted=False``, answers ``pending`` and the Job stays ``cancelling`` with
    ``held_slots=1`` forever (the field case of 2026-11-29).
    """
    job_id = await _create_running(jobs_db, key="synthetic-nodispatch-create-1")
    _seed_reserved_lease(jobs_db, job_id)
    await _accept_cancellation_with_claim(jobs_db, job_id)
    _seed_submit_intent(jobs_db, job_id, dispatched=False)
    capacity = _capacity(jobs_db)
    settlement = _PublicJobsSettlement(jobs_db.jobs, capacity)
    confirmer = _RecordingConfirmer(jobs_db, settlement)
    reconciler = JobCancellationReconciler(
        store=PostgresCancellationReconciliationStore(jobs_db.pool),
        confirmer=cast(Any, confirmer),
        unconfirmed=_NoJudgment(),
        min_age_seconds=0,
        max_attempts=3,
    )
    batch = await reconciler.run_once(now_us=time.time_ns() // 1_000 + 1_000_000)
    assert batch.claimed == 1 and batch.settled == 1, batch
    assert confirmer.calls == [True]
    assert jobs_db.query("SELECT state FROM speech_jobs WHERE job_id = %s", (job_id,)) == [
        {"state": "cancelled"}
    ]
    assert _lease_row(jobs_db, job_id) == {"lease_state": "released", "cleanup_state": "complete"}
    assert _held_rows(jobs_db) == ([{"held_slots": 0}], [{"held_attempts": 0}])


async def test_reconciliation_keeps_the_lease_when_the_submit_was_dispatched(
    jobs_db: JobSandbox,
) -> None:
    """The same shape with ``dispatched_at_us`` set must keep asking for a stop.

    ``failed`` / ``not_required`` alone proves nothing once the submission left: the
    engine may be running it. The candidate query therefore requires that **no**
    intent of the operation was ever dispatched.

    Injection that must turn this red: removing the ``NOT EXISTS`` guard -- the
    confirmer then receives ``not_submitted=True``, the Job closes as ``cancelled``
    and both capacity assertions below fail, i.e. a live execution's slot is returned.
    """
    job_id = await _create_running(jobs_db, key="synthetic-dispatched-create-1")
    _seed_reserved_lease(jobs_db, job_id)
    await _accept_cancellation_with_claim(jobs_db, job_id)
    # Two attempts of the same operation, each with its own lease: the first never
    # left, the second was dispatched. The operation-level fact is "no intent was
    # ever dispatched", so the undispatched row alone must not open the early exit.
    retry_lease = _seed_second_lease(jobs_db, job_id)
    _seed_submit_intent(jobs_db, job_id, dispatched=False, submit_id="submit-never-left")
    _seed_submit_intent(
        jobs_db,
        job_id,
        dispatched=True,
        submit_id=submit_intent_identity(job_id),
        lease_id=retry_lease,
    )
    capacity = _capacity(jobs_db)
    settlement = _PublicJobsSettlement(jobs_db.jobs, capacity)
    confirmer = _RecordingConfirmer(jobs_db, settlement)
    reconciler = JobCancellationReconciler(
        store=PostgresCancellationReconciliationStore(jobs_db.pool),
        confirmer=cast(Any, confirmer),
        unconfirmed=_NoJudgment(),
        min_age_seconds=0,
        max_attempts=3,
    )
    batch = await reconciler.run_once(now_us=time.time_ns() // 1_000 + 1_000_000)
    assert batch.claimed == 1 and batch.settled == 0, batch
    assert confirmer.calls == [False]
    assert jobs_db.query("SELECT state FROM speech_jobs WHERE job_id = %s", (job_id,)) == [
        {"state": "cancelling"}
    ]
    assert jobs_db.query(
        "SELECT DISTINCT lease_state, cleanup_state FROM admission_leases WHERE operation_id = %s",
        (job_id,),
    ) == [{"lease_state": "reserved", "cleanup_state": "pending"}]
    assert _held_rows(jobs_db) == ([{"held_slots": 1}], [{"held_attempts": 1}])
