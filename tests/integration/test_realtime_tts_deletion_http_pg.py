"""Confirm realtime TTS content deletion through the existing Speech HTTP routes."""

from asyncio import StreamWriter
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from tests.integration.test_coordination_foundation import Foundation
from tests.integration.test_coordination_foundation import foundation as foundation
from tests.integration.test_gateway_recovery_sweep import (
    ScriptedTerminations,
    termination_evidence_for,
)
from tests.integration.test_production_leases import LeaseDatabase
from tests.integration.test_production_leases import lease_database as lease_database
from tests.integration.test_realtime_tts_closure_pg import _persist_session_close
from tests.integration.test_realtime_tts_stream_pg import (
    _CHUNK,
    _DEPLOYMENT,
    _SESSION,
    _TEXT,
    NativeRequest,
    PreparedStream,
    _claim,
    _native,
    _sse_response,
)
from tests.integration.test_realtime_tts_stream_pg import prepared as prepared
from tests.integration.test_speech_deletion_execute_pg import (
    ROLE_PASSWORD,
    Sandbox,
    _confirm,
    _execute,
    _ledger,
    _post,
    _preview,
    _provision_writer,
)
from tests.integration.test_speech_deletion_plans_pg import _body
from tests.integration.test_speech_deletion_read_pg import _get
from tests.integration.test_tts_durable_pg import database as database
from tests.unit.backend.test_health import _settings
from tests.unit.gateway.test_vllm_tts import SPEECH_DONE, _speech_pcm

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.speech.application.deletions import SpeechDeletions
from speechnexus_backend.speech.domain.lease_release import ReleaseLease
from speechnexus_backend.speech.infrastructure.deletion_executions_postgres import (
    PostgresDeletionExecutions,
)
from speechnexus_backend.speech.infrastructure.deletion_plans_postgres import PostgresDeletionPlans
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool, speech_pool
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    realtime_tts_deletion_grants,
)
from speechnexus_gateway.application.query_execution import ExecutionQueryService
from speechnexus_gateway.application.realtime_tts_closure import RealtimeTtsClosureService
from speechnexus_gateway.application.recover_executions import ExecutionRecoveryService

pytestmark = pytest.mark.integration


def _app(pool: SpeechPool, workspace: str, deployment: str | None = _DEPLOYMENT) -> Any:
    return create_app(
        settings=_settings(),
        deletions=SpeechDeletions(
            PostgresDeletionPlans(pool, deployment_id=deployment),
            workspace_id=workspace,
            executions=PostgresDeletionExecutions(pool, deployment_id=deployment),
        ),
    )


async def _send_units(prepared: PreparedStream) -> None:
    async def respond(writer: StreamWriter, request: NativeRequest) -> None:
        writer.write(_sse_response(request) + _speech_pcm(_CHUNK) + SPEECH_DONE)
        await writer.drain()

    async def on_pcm(_start: int, pcm: bytes) -> None:
        assert pcm == _CHUNK

    async with _native(respond) as (port, calls):
        processor = prepared.processor(port)
        claim = _claim(processor, prepared.opening)
        for sequence in (0, 2):
            await processor.synthesize(claim, text_seq=sequence, text=_TEXT, on_pcm=on_pcm)
        assert len(calls) == 2


def _release(
    prepared: PreparedStream, foundation: Foundation, lease_database: LeaseDatabase
) -> None:
    _persist_session_close(foundation)
    identity = prepared.request.identity
    source = ScriptedTerminations()
    source.evidence[identity.submit_intent_id] = termination_evidence_for(
        identity.submit_intent_id,
        instance_id=identity.instance_id,
        instance_generation=identity.instance_generation,
    )
    termination = ExecutionRecoveryService(
        ingress=prepared.ingress,
        ledger=prepared.ledger,
        submissions=ExecutionQueryService(ingress=prepared.ingress, ledger=prepared.ledger),
        terminations=source,
    )
    assert (
        RealtimeTtsClosureService(
            ingress=prepared.ingress, ledger=prepared.ledger, termination_recovery=termination
        ).sweep()
        == 1
    )
    assert (
        lease_database.port.release_lease(ReleaseLease(identity.lease_id, 1)).outcome == "committed"
    )


async def test_confirm_erases_only_original_tts_bodies_after_verified_release(
    foundation: Foundation, prepared: PreparedStream, lease_database: LeaseDatabase
) -> None:
    db = foundation.database
    identity = prepared.request.identity
    operation = identity.operation_id
    workspace = identity.workspace_id
    db.query(
        'UPDATE speech_realtime_sessions SET command=command || \'{"task_kind":"tts_realtime"}\' '
        "WHERE deployment_id=%s AND session_id=%s",
        (_DEPLOYMENT, _SESSION),
    )
    for ws in (workspace, "other-workspace"):
        db.query(
            "INSERT INTO speech_workspaces "
            "(workspace_id, display_name, workspace_state, created_at_us) "
            "VALUES (%s, 'Synthetic', 'active', 1) ON CONFLICT DO NOTHING",
            (ws,),
        )
    await _send_units(prepared)

    sandbox = Sandbox(db.url, db.schema)
    role, admin = _provision_writer(sandbox, include_execution=True)
    pool = speech_pool(make_conninfo(db.url, user=role, password=ROLE_PASSWORD), schema=db.schema)
    try:
        grants = realtime_tts_deletion_grants(db.schema, role)
        for grant in grants:
            admin.execute(grant)
        pool.open()
        app = _app(pool, workspace)
        route = "/v1/nexus/deletion-plans"
        body = _body("operation_content", operation, 1)
        for wrong in (_app(pool, workspace, "other-deployment"), _app(pool, "other-workspace")):
            assert (await _post(wrong, route, body, "preview-wrong-scope")).status_code == 404

        active = await _preview(app, "operation_content", operation, 1, "preview-active")
        assert not active["eligible"]
        blocked = await _execute(app, _confirm(active), "delete-active")
        assert blocked.status_code == 202 and blocked.json()["status"] == "blocked"

        _release(prepared, foundation, lease_database)
        plan = await _preview(app, "operation_content", operation, 1, "preview-released")
        assert plan["eligible"] and _TEXT not in str(plan)
        [row] = db.query(
            "SELECT content_snapshot FROM speech_deletion_plans WHERE id=%s", (plan["id"],)
        )
        facts = row["content_snapshot"]["gateway_realtime_tts"]
        assert (facts["operation_id"], facts["attempt_id"], facts["submit_intent_id"]) == (
            operation,
            identity.attempt_id,
            identity.submit_intent_id,
        )
        assert [unit["text_seq"] for unit in facts["units"]] == [0, 2]
        assert _TEXT not in str(facts)
        wrong = _app(pool, workspace, "other-deployment")
        assert (await _post(wrong, route, body, "preview-released")).status_code == 404
        assert (await _execute(wrong, _confirm(plan), "delete-released")).status_code == 404

        # Changing an ordered unit's metadata after preview invalidates the plan.
        db.query(
            "UPDATE gateway_realtime_tts_units SET policy_digest=%s WHERE text_seq=2",
            ("sha256:" + "e" * 64,),
        )
        stale = await _execute(app, _confirm(plan), "delete-released")
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "deletion_plan_changed"
        assert _ledger(sandbox, "delete-released") == []
        db.query(
            "UPDATE gateway_realtime_tts_units SET policy_digest=%s WHERE text_seq=2",
            (facts["units"][1]["policy_digest"],),
        )

        # Only the narrow definer can clear the units. Failure rolls back the new ledger row.
        with pytest.raises(psycopg.errors.InsufficientPrivilege), pool.connection() as connection:
            connection.execute("SELECT request_document FROM gateway_realtime_tts_units")
        redact_grant = next(
            grant for grant in grants if "speech_redact_realtime_tts_units" in grant
        )
        revoke = redact_grant.replace("GRANT EXECUTE", "REVOKE EXECUTE", 1).replace(
            " TO ", " FROM "
        )
        admin.execute(revoke)
        unavailable = await _execute(app, _confirm(plan), "delete-released")
        assert unavailable.status_code == 503
        assert unavailable.json()["error"]["code"] == "deletion_not_configured"
        assert _ledger(sandbox, "delete-released") == []
        assert db.query(
            "SELECT count(*) AS n FROM gateway_realtime_tts_units "
            "WHERE request_document IS NOT NULL"
        ) == [{"n": 2}]
        admin.execute(redact_grant)

        protected_queries = (
            "SELECT * FROM admission_attempts ORDER BY attempt_id",
            "SELECT * FROM admission_leases ORDER BY lease_id",
            "SELECT * FROM execution_stop_evidence ORDER BY submit_intent_id",
            "SELECT * FROM gateway_realtime_tts_unit_terminals ORDER BY text_seq",
            "SELECT * FROM workspace_quotas ORDER BY workspace_id",
        )
        evidence = [db.query(query) for query in protected_queries]
        deleted = await _execute(app, _confirm(plan), "delete-released")
        assert deleted.status_code == 202, deleted.text
        result = deleted.json()
        assert result["status"] == "succeeded" and result["result"]["deleted"] == [plan["target"]]
        replay = await _execute(app, _confirm(plan), "delete-released")
        assert replay.json() == result
        assert (await _get(app, result["id"])).json() == result
        assert (await _get(wrong, result["id"])).status_code == 404
        assert (await _get(wrong, blocked.json()["id"])).status_code == 404
        unbound = _app(pool, workspace, None)
        assert (await _get(unbound, result["id"])).status_code == 404
        assert (await _execute(unbound, _confirm(plan), "delete-released")).status_code == 404
        assert (await _execute(wrong, _confirm(plan), "delete-released")).status_code == 404
        assert (await _post(app, route, body, "preview-after-delete")).status_code == 404
        assert db.query(
            "SELECT text_seq, request_document, command_deletion_job_id "
            "FROM gateway_realtime_tts_units ORDER BY text_seq"
        ) == [
            {"text_seq": seq, "request_document": None, "command_deletion_job_id": result["id"]}
            for seq in (0, 2)
        ]
        assert [db.query(query) for query in protected_queries] == evidence
    finally:
        pool.close()
        admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
        admin.close()
