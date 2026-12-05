"""Exercise confirmed realtime TTS erasure under the production PostgreSQL ACLs."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege
from psycopg.types.json import Jsonb
from tests.integration.test_coordination_foundation import Foundation
from tests.integration.test_coordination_foundation import foundation as foundation
from tests.integration.test_gateway_recovery_sweep import (
    ScriptedTerminations,
    termination_evidence_for,
)
from tests.integration.test_production_leases import LeaseDatabase
from tests.integration.test_production_leases import lease_database as lease_database
from tests.integration.test_realtime_tts_closure_pg import _persist_session_close, _unit_intent
from tests.integration.test_realtime_tts_stream_pg import _DEPLOYMENT, PreparedStream, _claim
from tests.integration.test_realtime_tts_stream_pg import prepared as prepared
from tests.integration.test_tts_durable_pg import database as database

from speechnexus_backend.speech.domain.lease_release import ReleaseLease
from speechnexus_backend.speech.infrastructure.job_schema import (
    deletion_execution_grants,
    deletion_plan_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    REALTIME_TTS_SNAPSHOT_KEY,
    realtime_tts_deletion_grants,
)
from speechnexus_gateway.application.query_execution import ExecutionQueryService
from speechnexus_gateway.application.realtime_tts_closure import RealtimeTtsClosureService
from speechnexus_gateway.application.recover_executions import ExecutionRecoveryService
from speechnexus_gateway.domain.command_redaction import (
    AuthorizedCommandRedaction,
    RedactExecutionCommand,
)
from speechnexus_gateway.domain.submission import InvalidExecutionRequestError

pytestmark = pytest.mark.integration
_PLAN = "plan-tts-proof"
_DELETION = "deletion-tts-proof"
_DIGEST = "sha256:" + "f" * 64
_FACTS = "SELECT speech_realtime_tts_deletion_facts(%s,%s,%s,%s) AS facts"
_REDACT = "SELECT speech_redact_realtime_tts_units(%s) AS outcome"


@pytest.fixture
def unit(foundation: Foundation, prepared: PreparedStream) -> None:
    identity = prepared.request.identity
    db = foundation.database
    db.query(
        "UPDATE speech_realtime_sessions "
        'SET command = command || \'{"task_kind":"tts_realtime"}\'::jsonb'
    )
    db.query(
        "INSERT INTO speech_workspaces (workspace_id, display_name, workspace_state, "
        "created_at_us) "
        "VALUES (%s,'Synthetic TTS','active',1) ON CONFLICT DO NOTHING",
        (identity.workspace_id,),
    )
    for grant in (
        *deletion_plan_grants(db.schema, foundation.speech_role),
        *deletion_execution_grants(db.schema, foundation.speech_role),
        *realtime_tts_deletion_grants(db.schema, foundation.speech_role),
    ):
        db.query(grant)
    claim = _claim(prepared.processor(1), prepared.opening)
    prepared.ledger.begin_realtime_tts_unit(
        prepared.opening,
        claim,
        _unit_intent(),
        gateway_id=identity.gateway_id,
        host_node_id=identity.host_node_id,
    )
    _persist_session_close(foundation)


def _settle(prepared: PreparedStream, leases: LeaseDatabase) -> None:
    identity = prepared.request.identity
    key = identity.submit_intent_id
    source = ScriptedTerminations()
    source.evidence[key] = termination_evidence_for(
        key, instance_id=identity.instance_id, instance_generation=identity.instance_generation
    )
    recovery = ExecutionRecoveryService(
        ingress=prepared.ingress,
        ledger=prepared.ledger,
        submissions=ExecutionQueryService(ingress=prepared.ingress, ledger=prepared.ledger),
        terminations=source,
    )
    closure = RealtimeTtsClosureService(
        ingress=prepared.ingress, ledger=prepared.ledger, termination_recovery=recovery
    )
    assert closure.sweep() == 1
    assert leases.port.release_lease(ReleaseLease(identity.lease_id, 1)).outcome == "committed"


def _facts(connection: Any, prepared: PreparedStream, *, lock: bool = False) -> dict[str, Any]:
    identity = prepared.request.identity
    row = connection.execute(
        _FACTS, (_DEPLOYMENT, identity.workspace_id, identity.operation_id, lock)
    ).fetchone()
    assert isinstance(row["facts"], dict)
    return row["facts"]


def _permit(connection: Any, facts: dict[str, Any], *, extra_target: bool = False) -> None:
    now = datetime.now(UTC)
    workspace, operation = facts["workspace_id"], facts["operation_id"]
    connection.execute(
        "INSERT INTO speech_deletion_plans (id, workspace_id, target_owner, target_kind, "
        "target_id, target_revision, target_digest, mode, plan_revision, plan_digest, "
        "idempotency_key_digest, intent_digest, created_at, expires_at, dependencies, "
        "content_snapshot) VALUES (%s,%s,'speech','operation_content',%s,'1',%s,'ordinary','1',%s, "
        "%s,%s,%s,%s,'[]',%s)",
        (
            _PLAN,
            workspace,
            operation,
            facts["target_digest"],
            _DIGEST,
            "a" * 64,
            "b" * 64,
            now,
            now + timedelta(seconds=300),
            Jsonb({REALTIME_TTS_SNAPSHOT_KEY: facts}),
        ),
    )
    targets = [["speech", "operation_content", operation, "1"]]
    if extra_target:
        targets.append(["speech", "operation_content", "other-operation", "1"])
    connection.execute(
        "INSERT INTO speech_deletion_ledger (id, workspace_id, plan_id, plan_revision, "
        "plan_digest, target_owner, target_kind, target_id, target_revision, "
        "idempotency_key_digest, intent_digest, deleted, retained, status, cleanup_state, "
        "created_at, updated_at, completed_at) VALUES (%s,%s,%s,'1',%s,'speech', "
        "'operation_content',%s,'1',%s,%s,%s,'[]','succeeded','complete',%s,%s,%s)",
        (
            _DELETION,
            workspace,
            _PLAN,
            _DIGEST,
            operation,
            "c" * 64,
            "d" * 64,
            Jsonb(targets),
            now,
            now,
            now,
        ),
    )


def _redact(connection: Any) -> str:
    outcome = connection.execute(_REDACT, (_DELETION,)).fetchone()["outcome"]
    assert isinstance(outcome, str)
    return outcome


def _bodies(foundation: Foundation, prepared: PreparedStream) -> tuple[Any, Any]:
    key = (prepared.request.identity.submit_intent_id,)
    return (
        foundation.database.query("SELECT * FROM submit_intents WHERE submit_intent_id=%s", key)[0],
        foundation.database.query(
            "SELECT * FROM gateway_realtime_tts_units WHERE submit_intent_id=%s", key
        )[0],
    )


def test_confirmed_redaction_replays_original_tombstone_and_restores_no_body(
    foundation: Foundation, prepared: PreparedStream, lease_database: LeaseDatabase, unit: None
) -> None:
    _settle(prepared, lease_database)
    db = foundation.database
    before = _bodies(foundation, prepared)
    tables = ("execution_stop_evidence", "admission_leases", "output_sample_intervals")
    retained = [db.query(f"SELECT * FROM {table}") for table in tables]
    with foundation.connection("speech") as writer:
        assert _redact(writer) == "unauthorized"
        with writer.transaction():
            facts = _facts(writer, prepared, lock=True)
            assert facts["eligible"] and not facts["already_redacted"]
            assert [unit["request_digest"] for unit in facts["units"]] == [
                before[1]["request_digest"]
            ]
            assert (
                writer.execute(
                    _FACTS, (_DEPLOYMENT, "other-workspace", facts["operation_id"], False)
                ).fetchone()["facts"]
                is None
            )
            _permit(writer, facts)
            assert _redact(writer) == "committed"
        redacted = _bodies(foundation, prepared)
        assert _redact(writer) == "replayed"
        assert _bodies(foundation, prepared) == redacted
        assert _facts(writer, prepared)["already_redacted"]

        tombstone = {
            "request_document",
            "command_redacted_at_us",
            "command_deletion_job_id",
            "command_deletion_evidence_digest",
        }
        for original, current, untouched in zip(
            before, redacted, ({"version", "updated_at_us"}, set()), strict=True
        ):
            assert original["request_document"] is not None and current["request_document"] is None
            assert current["command_deletion_job_id"] == _DELETION
            assert current["command_deletion_evidence_digest"] == _DIGEST
            assert {
                key: value for key, value in original.items() if key not in tombstone | untouched
            } == {key: value for key, value in current.items() if key not in tombstone | untouched}
        assert redacted[0]["version"] == before[0]["version"] + 1
        assert redacted[0]["command_redacted_at_us"] == redacted[1]["command_redacted_at_us"]

        # Model a restore of the matching pre-erase state with the accepted ledger
        # already recovered. Never expose this intermediate state to a reader.
        with db.blocker() as backup:
            backup.execute(
                "UPDATE submit_intents SET request_document=%s, version=%s, updated_at_us=%s, "
                "command_redacted_at_us=NULL, command_deletion_job_id=NULL, "
                "command_deletion_evidence_digest=NULL WHERE submit_intent_id=%s",
                tuple(
                    before[0][column]
                    for column in (
                        "request_document",
                        "version",
                        "updated_at_us",
                        "submit_intent_id",
                    )
                ),
            )
            backup.execute(
                "UPDATE gateway_realtime_tts_units SET request_document=%s, "
                "command_redacted_at_us=NULL, command_deletion_job_id=NULL, "
                "command_deletion_evidence_digest=NULL WHERE submit_intent_id=%s",
                (before[1]["request_document"], before[1]["submit_intent_id"]),
            )
            assert _redact(backup) == "committed"
            backup.commit()
        assert _bodies(foundation, prepared) == redacted
    assert [db.query(f"SELECT * FROM {table}") for table in tables] == retained


@pytest.mark.parametrize("injected", ["missing_stop", "changed_unit", "extra_target", "wrong_body"])
def test_redaction_refuses_unproven_stop_or_a_changed_permit(
    foundation: Foundation,
    prepared: PreparedStream,
    lease_database: LeaseDatabase,
    unit: None,
    injected: str,
) -> None:
    _settle(prepared, lease_database)
    db = foundation.database
    with foundation.connection("speech") as writer:
        facts = _facts(writer, prepared)
        assert facts["eligible"]
        if injected == "missing_stop":
            db.query("DELETE FROM execution_stop_evidence")
            assert not _facts(writer, prepared)["eligible"]
        elif injected == "wrong_body":
            db.query("UPDATE gateway_realtime_tts_units SET request_document='changed'")
            assert not _facts(writer, prepared)["eligible"]
        elif injected == "changed_unit":
            facts["units"][0]["request_digest"] = _DIGEST
        original = _bodies(foundation, prepared)
        with writer.transaction(force_rollback=True):
            _permit(writer, facts, extra_target=injected == "extra_target")
            assert (
                _redact(writer)
                == {
                    "missing_stop": "blocked",
                    "changed_unit": "changed",
                    "extra_target": "unauthorized",
                    "wrong_body": "blocked",
                }[injected]
            )
    assert _bodies(foundation, prepared) == original
    assert not db.query("SELECT 1 FROM speech_deletion_ledger")


def test_unit_failure_rolls_back_both_bodies_and_ledger(
    foundation: Foundation, prepared: PreparedStream, lease_database: LeaseDatabase, unit: None
) -> None:
    _settle(prepared, lease_database)
    db = foundation.database
    original = _bodies(foundation, prepared)
    db.query("ALTER TABLE gateway_realtime_tts_units ADD CHECK (request_document IS NOT NULL)")
    with (
        foundation.connection("speech") as writer,
        pytest.raises(CheckViolation),
        writer.transaction(),
    ):
        _permit(writer, _facts(writer, prepared, lock=True))
        _redact(writer)
    assert _bodies(foundation, prepared) == original
    assert not db.query("SELECT 1 FROM speech_deletion_ledger")


def test_runtime_gateway_and_job_writer_cannot_directly_update_units(
    foundation: Foundation, prepared: PreparedStream, unit: None
) -> None:
    for role in ("speech", "gateway"):
        with foundation.connection(role) as connection, pytest.raises(InsufficientPrivilege):
            connection.execute("UPDATE gateway_realtime_tts_units SET request_document=NULL")
    with foundation.connection("gateway") as gateway:
        with pytest.raises(InsufficientPrivilege):
            _redact(gateway)
        with pytest.raises(InsufficientPrivilege):
            _facts(gateway, prepared)
    with foundation.connection("speech") as writer:
        assert not _facts(writer, prepared)["eligible"]
        with pytest.raises(InsufficientPrivilege):
            writer.execute("SELECT request_document FROM gateway_realtime_tts_units")
    current = prepared.ledger.get(prepared.request.identity.submit_intent_id)
    assert current is not None
    permit = AuthorizedCommandRedaction(
        RedactExecutionCommand(
            current.identity.submit_intent_id, current.version, _DELETION, _DIGEST
        ),
        current.identity,
    )
    with pytest.raises(InvalidExecutionRequestError, match="confirmed operation deletion"):
        prepared.ledger.redact_execution_command(permit)
