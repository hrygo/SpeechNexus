"""Gateway profile views expose the original duplex stage facts and keep their ACLs."""

from __future__ import annotations

import json
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from psycopg.rows import dict_row
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from tests.integration.test_realtime_duplex_atomic_pg import DuplexAdmission
from tests.integration.test_realtime_duplex_atomic_pg import duplex_admission as duplex_admission
from tests.integration.test_realtime_tts_public_admission_pg import _dsn
from tests.integration.test_realtime_tts_public_admission_pg import database as database
from tests.integration.test_realtime_tts_public_admission_pg import (
    realtime_tts_admission as realtime_tts_admission,
)
from tests.support.migrations import ROOT

from speechnexus_backend.speech.infrastructure.admission_codec import business_command_from_value
from speechnexus_backend.speech.infrastructure.realtime_session_fence_schema import (
    gateway_realtime_pcm_profile_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    realtime_tts_profile_grants,
)

pytestmark = pytest.mark.integration
_CONNECTION = "conn-profile-original"
_PREVIOUS_REVISION = "0085_realtime_tts_unit_redaction"
_DUPLEX_REVISION = "0086_realtime_duplex_profiles"
_PRE_OUTBOX_RETIREMENT_REVISION = "0093_runtime_budget_revisions"


def _profiles(
    connection: psycopg.Connection[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    return (
        connection.execute("SELECT * FROM gateway_realtime_pcm_profiles").fetchall(),
        connection.execute("SELECT * FROM gateway_realtime_tts_profiles").fetchall(),
    )


def _reserve(duplex: DuplexAdmission) -> None:
    store = duplex.store()
    session = store.create(duplex.intent)
    store.reserve_connection(session.deployment_id, session.session_id, _CONNECTION)


def _step_below_outbox_retirement(admin: psycopg.Connection[dict[str, Any]], schema: str) -> None:
    # 0094_retire_delivered_at_us is a one-way column retirement (downgrade raises
    # RuntimeError, mirroring 0070). Reconstruct 0093's outbox column/index shape
    # before exercising 0086's reversible 0085 <-> 0086 view downgrade/upgrade.
    schema_id = sql.Identifier(schema)
    admin.execute(sql.SQL("DROP INDEX {}.idx_outbox_pending_kind").format(schema_id))
    admin.execute(
        sql.SQL(
            "ALTER TABLE {}.coordination_outbox "
            "ADD COLUMN delivered_at_us BIGINT CHECK (delivered_at_us >= 0)"
        ).format(schema_id)
    )
    admin.execute(
        sql.SQL(
            "CREATE INDEX idx_outbox_pending_kind "
            "ON {}.coordination_outbox (event_kind, delivered_at_us, event_id)"
        ).format(schema_id)
    )
    admin.execute(
        sql.SQL("UPDATE {}.alembic_version SET version_num = %s").format(schema_id),
        (_PRE_OUTBOX_RETIREMENT_REVISION,),
    )


def test_duplex_gateway_profiles_keep_pre_upgrade_acl_and_project_only_their_stage(
    duplex_admission: DuplexAdmission,
) -> None:
    duplex = duplex_admission
    db = duplex.setup.database
    _reserve(duplex)
    facts = duplex.snapshot()
    [operation] = facts["admission_operations"]
    body = json.loads(operation["request_document"])
    asr, tts = (body["session_command"]["components"][lane] for lane in ("asr", "tts"))
    leases = {lease["pool_id"]: lease for lease in facts["admission_leases"]}
    asr_lease, tts_lease = leases["asr-realtime"], leases["tts-realtime"]

    role = db.role.replace("_writer_", "_profile_")
    role_name = sql.Identifier(role)
    engine = create_engine(
        _dsn().replace("postgresql://", "postgresql+psycopg://", 1),
        poolclass=NullPool,
        hide_parameters=True,
    )
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["schema"] = db.schema
    created_role = False
    try:
        _step_below_outbox_retirement(db.admin, db.schema)
        with engine.connect() as migration:
            config.attributes["connection"] = migration
            command.downgrade(config, _PREVIOUS_REVISION)
            db.admin.execute(sql.SQL("CREATE ROLE {}").format(role_name))
            created_role = True
            db.admin.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(db.schema), role_name
                )
            )
            for grant in (
                *gateway_realtime_pcm_profile_grants(db.schema, role),
                *realtime_tts_profile_grants(db.schema, role),
            ):
                db.admin.execute(grant)
            with psycopg.connect(_dsn(), autocommit=True, row_factory=dict_row) as gateway:
                gateway.execute(
                    sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(db.schema))
                )
                gateway.execute(sql.SQL("SET ROLE {}").format(role_name))
                assert _profiles(gateway) == ([], [])
                command.upgrade(config, _DUPLEX_REVISION)
                pcm, synthesis = _profiles(gateway)
                assert pcm == [
                    {
                        "lease_id": asr_lease["lease_id"],
                        "stage_role": "asr_review",
                        **asr["input"],
                        **{
                            field: body["limits"][field]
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
                assert synthesis == [
                    {
                        "lease_id": tts_lease["lease_id"],
                        "sample_rate_hz": tts["output"]["sample_rate_hz"],
                        "voice_revision_id": tts["voice_revision_id"],
                        "gateway_policy_digest": tts["gateway_policy_digest"],
                        "command_digest": body["submit_command_digests"][tts_lease["stage_id"]],
                        **{
                            field: body["limits"][field]
                            for field in (
                                "input_credit_codepoints",
                                "output_credit_samples",
                                "max_output_audio_ms",
                                "max_message_bytes",
                                "max_session_duration_ms",
                            )
                        },
                    }
                ]
                for table, column in (
                    ("admission_operations", "request_document"),
                    ("admission_requests", "request_document"),
                    ("speech_realtime_sessions", "command"),
                ):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        gateway.execute(
                            sql.SQL("SELECT {} FROM {} WHERE FALSE").format(
                                sql.Identifier(column), sql.Identifier(table)
                            )
                        )
                command.downgrade(config, _PREVIOUS_REVISION)
                assert _profiles(gateway) == ([], [])
                command.upgrade(config, _DUPLEX_REVISION)
                assert _profiles(gateway) == (pcm, synthesis)
                command.upgrade(config, "head")
                assert _profiles(gateway) == (pcm, synthesis)
    finally:
        if created_role:
            db.admin.execute(sql.SQL("DROP OWNED BY {}").format(role_name))
            db.admin.execute(sql.SQL("DROP ROLE {}").format(role_name))
        engine.dispose()


def test_duplex_gateway_profiles_deny_incomplete_or_mismatched_original_receipts(
    duplex_admission: DuplexAdmission,
) -> None:
    duplex = duplex_admission
    _reserve(duplex)
    admin = duplex.setup.database.admin
    accepted = _profiles(admin)
    assert tuple(map(len, accepted)) == (1, 1)
    facts = duplex.snapshot()
    [operation] = facts["admission_operations"]
    [request] = facts["admission_requests"]
    leases = {lease["pool_id"]: lease for lease in facts["admission_leases"]}
    tts_stage_id = leases["tts-realtime"]["stage_id"]
    asr_stage_id = leases["asr-realtime"]["stage_id"]

    alterations = (
        ("DELETE FROM admission_leases WHERE stage_id = %s", (tts_stage_id,)),
        ("UPDATE admission_attempts SET required_stage_ids = %s", (json.dumps([asr_stage_id]),)),
        ("UPDATE admission_operations SET initial_attempt_id = 'attempt-other'", ()),
        ("UPDATE admission_attempts SET request_digest = %s", ("sha256:" + "0" * 64,)),
        ("UPDATE admission_operations SET request_document = request_document || ' '", ()),
        ("UPDATE admission_requests SET request_document = request_document || ' '", ()),
    )
    for statement, parameters in alterations:
        with admin.transaction(force_rollback=True):
            admin.execute(statement, parameters)
            assert _profiles(admin) == ([], []), statement

    # These documents have valid digests and the job agrees with the operation.
    # The independent receipt must still refuse identity and stage substitutions.
    original = json.loads(operation["request_document"])
    swapped_roles = {
        asr_stage_id: original["stage_roles"][tts_stage_id],
        tts_stage_id: original["stage_roles"][asr_stage_id],
    }
    original_submit = original["submit_commands"][tts_stage_id]
    wrong_stream = {
        **original_submit,
        "text_stream": {**original_submit["text_stream"], "stream_id": "conn-unrelated"},
    }
    changes: tuple[dict[str, Any], ...] = (
        {"connection_id": "conn-unrelated"},
        {"stream_epoch": "1"},
        {"stage_roles": ["asr_review", "tts_talker"]},
        {"stage_roles": swapped_roles},
        {"stage_roles": {**original["stage_roles"], "stage-extra": "asr_preview"}},
        {"submit_commands": {}},
        {
            "submit_command_digests": {
                asr_stage_id: original["submit_command_digests"][tts_stage_id]
            }
        },
        {"submit_command_digests": {tts_stage_id: "sha256:" + "0" * 64}},
        {
            "submit_commands": {tts_stage_id: wrong_stream},
            "submit_command_digests": {
                tts_stage_id: business_command_from_value(
                    wrong_stream, max_command_bytes=65_536
                ).request_digest,
            },
        },
    )
    for change in changes:
        amended = business_command_from_value({**original, **change}, max_command_bytes=65_536)
        with admin.transaction(force_rollback=True):
            admin.execute(
                "UPDATE admission_operations SET request_document = %s, request_digest = %s",
                (amended.document, amended.request_digest),
            )
            admin.execute(
                "UPDATE coordination_jobs SET request_digest = %s", (amended.request_digest,)
            )
            assert _profiles(admin) == ([], []), tuple(change)

    envelope = json.loads(request["request_document"])
    for wrong_stages in ({"not": "an array"}, [*envelope["stages"], "not an allocation"]):
        amended = business_command_from_value(
            {**envelope, "stages": wrong_stages}, max_command_bytes=65_536
        )
        with admin.transaction(force_rollback=True):
            admin.execute(
                "UPDATE admission_requests SET request_document = %s, request_digest = %s",
                (amended.document, amended.request_digest),
            )
            admin.execute(
                "UPDATE admission_attempts SET request_digest = %s", (amended.request_digest,)
            )
            admin.execute(
                "UPDATE speech_realtime_session_connections SET admission_request_digest = %s",
                (amended.request_digest,),
            )
            assert _profiles(admin) == ([], []), wrong_stages

    assert _profiles(admin) == accepted
