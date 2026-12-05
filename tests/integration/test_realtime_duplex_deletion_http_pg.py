"""Verify duplex TTS content deletion and recovery through the Speech routes."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from tests.fake.execution import fake_ingress
from tests.integration.test_gateway_recovery_sweep import (
    ScriptedTerminations,
    termination_evidence_for,
)
from tests.integration.test_realtime_duplex_atomic_pg import DuplexAdmission
from tests.integration.test_realtime_duplex_atomic_pg import (
    public_duplex_admission as public_duplex_admission,
)
from tests.integration.test_realtime_duplex_operations_pg import DuplexOperations, _target
from tests.integration.test_realtime_duplex_operations_pg import (
    duplex_operations as duplex_operations,
)
from tests.integration.test_realtime_session_admission_pg import _stream_open
from tests.integration.test_realtime_sessions_pg import database as database
from tests.integration.test_realtime_tts_deletion_http_pg import _app
from tests.integration.test_realtime_tts_public_admission_pg import (
    _dsn,
)
from tests.integration.test_realtime_tts_public_admission_pg import (
    realtime_tts_admission as realtime_tts_admission,
)
from tests.integration.test_speech_deletion_execute_pg import (
    ROLE_PASSWORD,
    Sandbox,
    _confirm,
    _execute,
    _post,
    _preview,
    _provision_writer,
)
from tests.integration.test_speech_deletion_plans_pg import _body
from tests.integration.test_speech_deletion_read_pg import _get

from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool, speech_pool
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    REALTIME_TTS_SNAPSHOT_KEY,
    realtime_tts_deletion_grants,
)
from speechnexus_gateway.application.query_execution import ExecutionQueryService
from speechnexus_gateway.application.realtime_tts_closure import RealtimeTtsClosureService
from speechnexus_gateway.application.realtime_tts_units import (
    RealtimeTtsUnitIntent,
    RealtimeTtsUnitTerminal,
    bind_realtime_tts_parameters,
)
from speechnexus_gateway.application.recover_executions import ExecutionRecoveryService
from speechnexus_gateway.domain.submission import ExecutionState

pytestmark = pytest.mark.integration
_PLANS = "/v1/nexus/deletion-plans"
_TEXT = "Synthetic duplex TTS text"
_REDACT = "SELECT speech_redact_realtime_tts_units(%s) AS outcome"


@contextmanager
def _deletion_writer(duplex: DuplexOperations) -> Iterator[tuple[str, SpeechPool]]:
    sandbox = Sandbox(_dsn(), duplex.db.schema)
    role, admin = _provision_writer(sandbox, include_execution=True)
    try:
        for grant in realtime_tts_deletion_grants(sandbox.schema, role):
            admin.execute(grant)
        dsn = make_conninfo(sandbox.url, user=role, password=ROLE_PASSWORD)
        with speech_pool(dsn, schema=sandbox.schema) as pool:
            yield role, pool
    finally:
        admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
        admin.close()


def _record_units(duplex: DuplexOperations, admission: DuplexAdmission) -> None:
    identity = duplex.tts
    receipt = duplex.store.reserve_connection(
        duplex.session.deployment_id, duplex.session.session_id, "conn-operations"
    )
    opening = _stream_open(identity, receipt)
    scope = _target(identity)
    base_policy = admission.setup.tts_policy
    claim = duplex.ledger.claim_realtime_tts_stream(
        opening,
        **scope,
        pcm_sample_rate_hz=base_policy.sample_rate_hz,
        input_credit_codepoints=100,
        max_message_bytes=8192,
        gateway_policy_digest=base_policy.digest,
    )
    command = claim.request.command
    assert isinstance(command, dict) and isinstance(command["parameters"], dict)
    policy = bind_realtime_tts_parameters(base_policy, command["parameters"])
    for sequence in (0, 2):
        unit = RealtimeTtsUnitIntent(sequence, _TEXT, "synthetic-tts", policy)
        dispatch = duplex.ledger.begin_realtime_tts_unit(opening, claim, unit, **scope)
        duplex.ledger.append_realtime_tts_pcm(dispatch, claim, dispatch.sample_start, 240, **scope)
        duplex.ledger.record_realtime_tts_unit_terminal(
            dispatch,
            RealtimeTtsUnitTerminal(
                dispatch.request_id, 240, policy.sample_rate_hz, policy.digest, datetime.now(UTC)
            ),
            **scope,
        )


def _record_stops(duplex: DuplexOperations) -> None:
    closed = duplex.client.post(f"{duplex.session_path}/cancellations", json={"mode": "drain"})
    assert closed.status_code == 202, closed.text
    asr, tts = duplex.asr, duplex.tts
    stopped = duplex.ledger.finalize_realtime_asr(asr.submit_intent_id, **_target(asr))
    assert stopped is not None and stopped.execution_state is ExecutionState.SUCCEEDED
    source = ScriptedTerminations()
    source.evidence[tts.submit_intent_id] = termination_evidence_for(
        tts.submit_intent_id,
        instance_id=tts.instance_id,
        instance_generation=tts.instance_generation,
    )
    ingress = fake_ingress(node_id=tts.host_node_id, gateway_id=tts.gateway_id)
    recovery = ExecutionRecoveryService(
        ingress=ingress,
        ledger=duplex.ledger,
        submissions=ExecutionQueryService(ingress=ingress, ledger=duplex.ledger),
        terminations=source,
    )
    assert (
        RealtimeTtsClosureService(
            ingress=ingress, ledger=duplex.ledger, termination_recovery=recovery
        ).sweep()
        == 1
    )
    stopped = duplex.ledger.get(tts.submit_intent_id)
    assert stopped is not None and stopped.execution_state is ExecutionState.ABORTED


def _tts_content(duplex: DuplexOperations) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    db = duplex.db.admin
    key = (duplex.tts.submit_intent_id,)
    [submit] = db.execute(
        "SELECT * FROM submit_intents WHERE submit_intent_id = %s", key
    ).fetchall()
    units = db.execute(
        "SELECT * FROM gateway_realtime_tts_units WHERE submit_intent_id = %s ORDER BY text_seq",
        key,
    ).fetchall()
    return submit, units


def _retained_evidence(duplex: DuplexOperations) -> dict[str, list[dict[str, Any]]]:
    db = duplex.db.admin
    evidence = {
        table: db.execute(
            sql.SQL("SELECT * FROM {} ORDER BY 1, 2").format(sql.Identifier(table))
        ).fetchall()
        for table in (
            "speech_realtime_session_connections",
            "admission_operations",
            "admission_attempts",
            "admission_leases",
            "execution_stop_evidence",
            "gateway_realtime_asr_segments",
            "gateway_realtime_tts_unit_terminals",
            "output_sample_intervals",
            "resource_pools",
            "workspace_quotas",
        )
    }
    evidence["asr_submit"] = db.execute(
        "SELECT * FROM submit_intents WHERE submit_intent_id = %s", (duplex.asr.submit_intent_id,)
    ).fetchall()
    return evidence


def _restore_and_replay(
    duplex: DuplexOperations,
    original: tuple[dict[str, Any], list[dict[str, Any]]],
    deletion_id: str,
    role: str,
) -> None:
    # Restore pre-delete bodies only inside a transaction that already holds the
    # original confirmed ledger and plan. Readers never see the restored bodies.
    db = duplex.db.admin
    submit, units = original
    with db.transaction():
        db.execute(
            "UPDATE submit_intents SET request_document = %s, version = %s, updated_at_us = %s, "
            "command_redacted_at_us = NULL, command_deletion_job_id = NULL, "
            "command_deletion_evidence_digest = NULL WHERE submit_intent_id = %s",
            tuple(
                submit[column]
                for column in ("request_document", "version", "updated_at_us", "submit_intent_id")
            ),
        )
        for unit in units:
            db.execute(
                "UPDATE gateway_realtime_tts_units SET request_document = %s, "
                "command_redacted_at_us = NULL, command_deletion_job_id = NULL, "
                "command_deletion_evidence_digest = NULL "
                "WHERE submit_intent_id = %s AND text_seq = %s",
                (unit["request_document"], unit["submit_intent_id"], unit["text_seq"]),
            )
        assert _tts_content(duplex) == original
        db.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
        [restored] = db.execute(_REDACT, (deletion_id,)).fetchall()
        assert restored["outcome"] == "committed"


async def test_duplex_tts_confirm_and_recover_redacts_only_the_original_tts_stage(
    duplex_operations: DuplexOperations, public_duplex_admission: DuplexAdmission
) -> None:
    duplex = duplex_operations
    db = duplex.db
    _record_units(duplex, public_duplex_admission)
    _record_stops(duplex)
    operation = duplex.get(duplex.operation_path("tts"))["id"]
    asr_operation = duplex.get(duplex.operation_path("asr"))["id"]
    assert operation == f"{duplex.tts.operation_id}-tts"
    deployment, workspace = duplex.session.deployment_id, duplex.session.workspace_id

    with _deletion_writer(duplex) as (role, pool):
        app = _app(pool, workspace, deployment)
        other_deployment = _app(pool, workspace, "other-deployment")
        before_release = _tts_content(duplex)
        blocked_plan = await _preview(
            app, "operation_content", operation, 1, "preview-before-release"
        )
        assert not blocked_plan["eligible"]
        blocked = await _execute(app, _confirm(blocked_plan), "delete-before-release")
        assert blocked.status_code == 202 and blocked.json()["status"] == "blocked"
        assert _tts_content(duplex) == before_release

        assert duplex.reconcile().cleanup_complete
        before = _tts_content(duplex)
        retained = _retained_evidence(duplex)
        asr_before = duplex.get(duplex.operation_path("asr"))
        tts_before = duplex.get(duplex.operation_path("tts"))
        for alias in (asr_operation, duplex.tts.operation_id):
            wrong = await _post(
                app, _PLANS, _body("operation_content", alias, 1), f"preview-wrong-{alias}"
            )
            assert wrong.status_code == 404, wrong.text
        wrong = await _post(
            other_deployment,
            _PLANS,
            _body("operation_content", operation, 1),
            "preview-wrong-deployment",
        )
        assert wrong.status_code == 404, wrong.text

        plan = await _preview(app, "operation_content", operation, 1, "preview-duplex-tts")
        assert plan["eligible"] and _TEXT not in str(plan)
        [stored] = db.admin.execute(
            "SELECT content_snapshot FROM speech_deletion_plans WHERE id = %s", (plan["id"],)
        ).fetchall()
        facts = stored["content_snapshot"][REALTIME_TTS_SNAPSHOT_KEY]
        assert (facts["operation_id"], facts["admission_operation_id"], facts["stage_id"]) == (
            operation,
            duplex.tts.operation_id,
            duplex.tts.stage_id,
        )
        assert (facts["submit_intent_id"], facts["lease_id"]) == (
            duplex.tts.submit_intent_id,
            duplex.tts.lease_id,
        )
        assert [fact["text_seq"] for fact in facts["units"]] == [0, 2]
        assert _TEXT not in str(facts)

        wrong_target = _body("operation_content", asr_operation, 1)["target"]
        wrong = await _execute(app, _confirm(plan, [wrong_target]), "delete-wrong-alias")
        assert wrong.status_code == 422
        assert wrong.json()["error"]["code"] == "deletion_confirmation_mismatch"

        # A submit carrying the sibling's command digest cannot authorize this TTS deletion.
        original_digest = before[0]["command_digest"]
        asr_digest = retained["asr_submit"][0]["command_digest"]
        change_digest = "UPDATE submit_intents SET command_digest = %s WHERE submit_intent_id = %s"
        assert original_digest != asr_digest
        db.admin.execute(change_digest, (asr_digest, duplex.tts.submit_intent_id))
        try:
            forged = await _post(
                app, _PLANS, _body("operation_content", operation, 1), "preview-forged-stage"
            )
            assert forged.status_code == 404, forged.text
            wrong = await _execute(app, _confirm(plan), "delete-duplex-tts")
            assert wrong.status_code == 409, wrong.text
            assert wrong.json()["error"]["code"] == "deletion_plan_changed"
        finally:
            db.admin.execute(change_digest, (original_digest, duplex.tts.submit_intent_id))
        assert _tts_content(duplex) == before
        assert _retained_evidence(duplex) == retained
        assert db.admin.execute(
            "SELECT status FROM speech_deletion_ledger ORDER BY status"
        ).fetchall() == [{"status": "blocked"}]

        deleted = await _execute(app, _confirm(plan), "delete-duplex-tts")
        assert deleted.status_code == 202, deleted.text
        result = deleted.json()
        assert result["status"] == "succeeded" and result["result"]["deleted"] == [plan["target"]]
        submit, units = _tts_content(duplex)
        for original, row in zip((before[0], *before[1]), (submit, *units), strict=True):
            assert original["request_document"] is not None and row["request_document"] is None
            assert row["request_digest"] == original["request_digest"]
            assert row["command_deletion_job_id"] == result["id"]
            assert row["command_deletion_evidence_digest"] == plan["plan_digest"]
        redacted = submit, units
        assert _retained_evidence(duplex) == retained
        assert duplex.get(duplex.operation_path("asr")) == asr_before
        assert duplex.get(duplex.operation_path("tts")) == tts_before
        assert (
            await _post(
                app, _PLANS, _body("operation_content", operation, 1), "preview-after-delete"
            )
        ).status_code == 404

        restarted = _app(pool, workspace, deployment)
        replay = await _execute(restarted, _confirm(plan), "delete-duplex-tts")
        assert replay.status_code == 202 and replay.json() == result
        assert (await _get(restarted, result["id"])).json() == result
        assert (
            await _execute(other_deployment, _confirm(plan), "delete-duplex-tts")
        ).status_code == 404
        with pool.connection() as connection:
            [row] = connection.execute(_REDACT, (result["id"],)).fetchall()
            assert row["outcome"] == "replayed"
        _restore_and_replay(duplex, before, result["id"], role)
        assert _tts_content(duplex) == redacted
        assert _retained_evidence(duplex) == retained
        assert db.admin.execute(
            "SELECT status FROM speech_deletion_ledger ORDER BY status"
        ).fetchall() == [{"status": "blocked"}, {"status": "succeeded"}]
