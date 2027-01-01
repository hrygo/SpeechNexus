"""Approve, publish and admit internal PCM observations against the production ledger."""

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from psycopg import sql
from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb
from pydantic import SecretStr
from tests.integration.test_operator_attested_qualification_pg import (
    APPROVAL,
    BINDING,
    BINDING_REVISION,
    BINDING_REVISION_ID,
    FENCING,
    GENERATION,
    POLICY,
    REVISION,
    REVISION_ID,
    SOURCE,
    VOICE,
    WORKSPACE,
    _probe_facts,
)
from tests.integration.test_realtime_managed_qualification_pg import (
    _authorization,
    _gateway_client,
    _issue,
)
from tests.integration.test_realtime_managed_qualification_pg import catalog as catalog
from tests.integration.test_realtime_managed_qualification_pg import database as database
from tests.integration.test_realtime_managed_qualification_pg import probe_dsn as probe_dsn
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_tts_gateway_ws_pg import _write_private
from tests.integration.test_realtime_tts_public_admission_pg import (
    _PROFILE,
    RealtimeTtsAdmission,
    _RealtimeLedger,
    _seed_profile,
)
from tests.integration.test_realtime_tts_public_stream_pg import _role
from tests.integration.test_realtime_tts_stream_pg import (
    _CHUNK,
    NativeRequest,
    _native,
    _sse_response,
)
from tests.unit.gateway.test_vllm_tts import SPEECH_DONE, _speech_pcm

from speechnexus_backend.ops.builtin_voice_publication import BuiltinVoicePublicationRejectedError
from speechnexus_backend.ops.managed_realtime_pcm_approval import (
    ManagedRealtimePcmApprovalError,
    approve_managed_realtime_pcm,
)
from speechnexus_backend.ops.realtime_pcm_observation import observe_probe
from speechnexus_backend.ops.realtime_qualification_probe import (
    PROBE_TEXT,
    RealtimePcmProbeEvidence,
    RealtimeQualificationProbe,
)
from speechnexus_backend.ops.run_realtime_tts_qualification import main as probe_cli
from speechnexus_backend.speech.application.profile_documents import encode_document
from speechnexus_backend.speech.application.realtime_session_cleanup import RealtimeSessionCleanup
from speechnexus_backend.speech.domain.configuration import document_digest
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.realtime_sessions import SessionRejectedError
from speechnexus_backend.speech.infrastructure.builtin_voice_grants import (
    builtin_publisher_grants,
    operator_attestation_writer_grants,
    qualification_writer_grants,
)
from speechnexus_backend.speech.infrastructure.leases_postgres import PostgresLeaseTransactions
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool, speech_pool
from speechnexus_backend.speech.infrastructure.publication_schema import publication_grants
from speechnexus_backend.speech.infrastructure.publications_postgres import PostgresPublications
from speechnexus_backend.speech.infrastructure.qualification_admission_grants import (
    PCM_OBSERVATIONS,
    managed_realtime_pcm_approval_grants,
    qualification_authorizer_grants,
    realtime_qualification_observer_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_cleanup_schema import (
    realtime_cleanup_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_recipe_file import load_realtime_tts_recipe
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    realtime_session_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
)
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_submit_requests
from speechnexus_gateway.domain.tts import TtsEngineFormat, TtsPolicy

pytestmark = pytest.mark.integration

_APPROVAL = "approval-managed-pcm"
_APPROVALS = "speech_builtin_voice_approvals"
_AUTHORIZATIONS = "speech_builtin_voice_probe_authorizations"


def _bound_profile_to_pcm_probe(db: Database) -> None:
    identity = (_PROFILE["id"], _PROFILE["revision"])
    row = db.admin.execute(
        "SELECT definition_json FROM speech_profile_revisions WHERE profile_id=%s AND revision=%s",
        identity,
    ).fetchone()
    assert row is not None
    profile = json.loads(row["definition_json"])
    profile["parameters"]["tts"]["planner"]["max_chars"] = len(PROBE_TEXT)
    document = encode_document(profile)
    db.admin.execute(
        "UPDATE speech_profile_revisions SET definition_json=%s,definition_digest=%s "
        "WHERE profile_id=%s AND revision=%s",
        (document.decode(), document_digest(document), *identity),
    )


@contextmanager
def _publisher(db: Database) -> Iterator[PostgresPublications]:
    with _role(db, "voice_publisher") as (role, dsn):
        for grant in (
            *publication_grants(db.schema, role),
            *builtin_publisher_grants(db.schema, role),
        ):
            db.admin.execute(grant)
        with speech_pool(dsn.get_secret_value(), schema=db.schema) as pool:
            yield PostgresPublications(pool)


async def _observe(
    setup: RealtimeTtsAdmission,
    authorization: dict[str, Any],
    directory: Path,
    admission_pool: SpeechPool,
    cleanup_pool: SpeechPool,
    observer_pool: SpeechPool,
) -> RealtimePcmProbeEvidence:
    await asyncio.to_thread(directory.mkdir)
    probe = RealtimeQualificationProbe(authorization, setup.recipe)
    db = setup.database
    full = probe.mode == "full_pcm"
    stop_native = asyncio.Event()
    response_finished = Event()

    async def respond(writer: asyncio.StreamWriter, request: NativeRequest) -> None:
        assert request.body["input"] == PROBE_TEXT
        data = _sse_response(request) + _speech_pcm(_CHUNK)
        writer.write(data + SPEECH_DONE if full else data)
        await writer.drain()
        if not full:
            await asyncio.wait_for(stop_native.wait(), timeout=8)
        response_finished.set()

    async with (
        _native(respond, retirement=lambda _: response_finished.is_set()) as (port, calls),
        _gateway_client(setup, directory, port) as (client, abort, _, _),
    ):
        cleanup = RealtimeSessionCleanup(
            PostgresRealtimeSessions(cleanup_pool),
            PostgresLeaseTransactions(cleanup_pool),
            deployment_id=probe.deployment_id,
            abort_gateways=(abort,),
        )
        store = probe.session_store(admission_pool)
        running = asyncio.create_task(observe_probe(probe, store, client, cleanup, observer_pool))
        try:
            if not full:
                async with asyncio.timeout(6):
                    while (
                        db.admin.execute(
                            "SELECT 1 FROM speech_realtime_session_closures "
                            "WHERE deployment_id=%s AND session_id=%s AND close_mode='abort'",
                            (probe.deployment_id, probe.session_id),
                        ).fetchone()
                        is None
                    ):
                        if running.done():
                            await running
                            pytest.fail("Cancellation probe returned without its durable abort")
                        await asyncio.sleep(0.02)
                stop_native.set()
            evidence = await asyncio.wait_for(running, timeout=12)
        finally:
            stop_native.set()
            if not running.done():
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)
        assert len(calls) == 1
        return evidence


@contextmanager
def _missing_observation(db: Database, authorization_id: str) -> Iterator[None]:
    row = db.admin.execute(
        f"DELETE FROM {PCM_OBSERVATIONS} WHERE authorization_id=%s RETURNING *",
        (authorization_id,),
    ).fetchone()
    assert row is not None
    try:
        yield
    finally:
        db.admin.execute(
            f"INSERT INTO {PCM_OBSERVATIONS} "
            "(authorization_id,mode,submit_intent_id,evidence,evidence_digest,recorded_at_us) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (
                row["authorization_id"],
                row["mode"],
                row["submit_intent_id"],
                Jsonb(row["evidence"]),
                row["evidence_digest"],
                row["recorded_at_us"],
            ),
        )


def _approval_arguments(
    directory: Path, ledger: _RealtimeLedger, full: Path, cancel: Path
) -> list[str]:
    arguments = [
        "--schema",
        ledger.schema,
        "--recipe-file",
        str(directory / "reviewed-realtime-tts.json"),
        "--authorization-file",
        str(full),
        "--cancel-authorization-file",
        str(cancel),
        "--approve",
        "--approval-id",
        _APPROVAL,
    ]
    release = ledger.release()
    for option, name in (
        ("pin", "artifact_pin"),
        ("manifest", "manifest"),
        ("report", "report"),
        ("scenario", "scenario_evidence"),
    ):
        path = directory / f"{option}.json"
        path.touch(mode=0o600)
        path.write_bytes(release[name])
        arguments.extend((f"--{option}-file", str(path)))
    return arguments


def _assert_cannot_write_managed_approval(
    pool: SpeechPool, approved: dict[str, Any], unused_authorization_id: str
) -> None:
    with pytest.raises(InsufficientPrivilege), pool.connection() as conn:
        conn.execute(
            f"INSERT INTO {_APPROVALS} "
            "(approval_id,voice_id,revision,revision_id,binding_revision_id,"
            "source_approval_id,facts,expires_at,probe_authorization_id,result_intent) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "unauthorized-copy",
                approved["voice_id"],
                approved["revision"],
                approved["revision_id"],
                approved["binding_revision_id"],
                approved["source_approval_id"],
                Jsonb(approved["facts"]),
                approved["expires_at"],
                unused_authorization_id,
                Jsonb(approved["result_intent"]),
            ),
        )


@pytest.mark.parametrize("catalog", [400, 32], indirect=True)
async def test_managed_pcm_pair_approves_publishes_and_admits_public_tts(
    catalog: tuple[RealtimeTtsAdmission, _RealtimeLedger],
    probe_dsn: SecretStr,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    setup, ledger = catalog
    db = setup.database
    schema = db.schema
    binding_limit = ledger.definition["parameter_domains"]["tts"]["max_input_codepoints"]
    public_limit = min(len(PROBE_TEXT), binding_limit)
    _bound_profile_to_pcm_probe(db)
    public = setup.store()
    with pytest.raises(SessionRejectedError, match="voice_not_published"):
        public.create(setup.intent)

    full_auth = _authorization(setup, ledger, "full_pcm")
    cancel_auth = _authorization(setup, ledger, "cancel_after_first_pcm")
    for auth in (full_auth, cancel_auth):
        # The private probe always observes the full approved sentence.
        plan = auth["session_plan"]
        plan["limits"]["input_credit_codepoints"] = len(PROBE_TEXT)
        _issue(db, auth)
    full_path = _write_private(tmp_path / "full-authorization.json", full_auth)
    cancel_path = _write_private(tmp_path / "cancel-authorization.json", cancel_auth)
    with (
        _role(db, "pcm_observer") as (observer, observer_dsn),
        _role(db, "pcm_cleanup") as (cleanup, cleanup_dsn),
        _role(db, "pcm_approver") as (approver, approver_dsn),
        speech_pool(probe_dsn.get_secret_value(), schema=schema) as admission_pool,
    ):
        for grant in (
            *realtime_qualification_observer_grants(schema, observer),
            *realtime_cleanup_grants(schema, cleanup),
            *qualification_writer_grants(schema, approver),
            *qualification_authorizer_grants(schema, approver),
            *managed_realtime_pcm_approval_grants(schema, approver),
        ):
            db.admin.execute(grant)
        with (
            speech_pool(observer_dsn.get_secret_value(), schema=schema) as observer_pool,
            speech_pool(cleanup_dsn.get_secret_value(), schema=schema) as cleanup_pool,
            speech_pool(approver_dsn.get_secret_value(), schema=schema) as approver_pool,
        ):
            writer = PostgresPublications(approver_pool)

            def approve(cancel: dict[str, Any] = cancel_auth) -> str:
                return approve_managed_realtime_pcm(
                    writer,
                    approval_id=_APPROVAL,
                    full_authorization=full_auth,
                    cancel_authorization=cancel,
                    recipe=setup.recipe,
                    **ledger.release(),
                )

            full = await _observe(
                setup, full_auth, tmp_path / "full", admission_pool, cleanup_pool, observer_pool
            )
            assert ledger.count(PCM_OBSERVATIONS) == 1
            with pytest.raises(
                ManagedRealtimePcmApprovalError, match="managed_realtime_pcm_approval_unverified"
            ):
                approve()
            assert ledger.count(_APPROVALS) == 0

            cancel = await _observe(
                setup, cancel_auth, tmp_path / "cancel", admission_pool, cleanup_pool, observer_pool
            )
            assert full.submit_intent_id != cancel.submit_intent_id
            assert ledger.count(PCM_OBSERVATIONS) == 2
            before_approval = ledger.snapshot()
            query_observations = f"SELECT * FROM {PCM_OBSERVATIONS} ORDER BY authorization_id"
            observations = db.admin.execute(query_observations).fetchall()
            with monkeypatch.context() as env:
                env.setenv(
                    "SPEECHNEXUS_REALTIME_QUALIFICATION_OBSERVER_DATABASE_URL",
                    observer_dsn.get_secret_value(),
                )
                for key in (
                    "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL",
                    "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL",
                    "SPEECHNEXUS_QUALIFICATION_WRITER_DATABASE_URL",
                    "SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL",
                    "SPEECHNEXUS_REALTIME_GATEWAY_CA_FILE",
                    "SPEECHNEXUS_REALTIME_GATEWAY_ROUTES",
                ):
                    env.delenv(key, raising=False)
                probe_cli(
                    [
                        "--schema",
                        schema,
                        "--recipe-file",
                        str(tmp_path / "reviewed-realtime-tts.json"),
                        "--authorization-file",
                        str(cancel_path),
                        "--observe",
                    ]
                )
            assert json.loads(capsys.readouterr().out) == asdict(cancel)
            assert db.admin.execute(query_observations).fetchall() == observations
            assert ledger.snapshot() == before_approval

            observer_role, approver_role = sql.Identifier(observer), sql.Identifier(approver)
            db.admin.execute(sql.SQL("GRANT {} TO {}").format(observer_role, approver_role))
            try:
                with pytest.raises(
                    ManagedRealtimePcmApprovalError,
                    match="managed_realtime_pcm_approval_writer_forbidden",
                ):
                    approve()
            finally:
                db.admin.execute(sql.SQL("REVOKE {} FROM {}").format(observer_role, approver_role))
            assert ledger.count(_APPROVALS) == 0

            with pytest.raises(
                ManagedRealtimePcmApprovalError, match="managed_realtime_pcm_approval_unverified"
            ):
                approve(full_auth)
            for key, value in (
                ("instance_generation", GENERATION + 1),
                ("fencing_token", FENCING + 1),
            ):
                wrong = cancel_auth | {key: value}
                db.admin.execute(
                    f"UPDATE {_AUTHORIZATIONS} SET intent=%s WHERE authorization_id=%s",
                    (Jsonb(wrong), cancel_auth["authorization_id"]),
                )
                try:
                    with pytest.raises(
                        ManagedRealtimePcmApprovalError,
                        match="managed_realtime_pcm_approval_unverified",
                    ):
                        approve(wrong)
                finally:
                    db.admin.execute(
                        f"UPDATE {_AUTHORIZATIONS} SET intent=%s WHERE authorization_id=%s",
                        (Jsonb(cancel_auth), cancel_auth["authorization_id"]),
                    )
                assert ledger.count(_APPROVALS) == 0
            original = db.admin.execute(
                f"SELECT evidence,evidence_digest FROM {PCM_OBSERVATIONS} "
                "WHERE authorization_id=%s",
                (cancel_auth["authorization_id"],),
            ).fetchone()
            assert original is not None
            misdirected = original["evidence"] | {"operation_id": full.operation_id}
            update = (
                f"UPDATE {PCM_OBSERVATIONS} SET evidence=%s,evidence_digest=%s "
                "WHERE authorization_id=%s"
            )
            db.admin.execute(
                update,
                (
                    Jsonb(misdirected),
                    canonical_digest(misdirected),
                    cancel_auth["authorization_id"],
                ),
            )
            try:
                with pytest.raises(
                    ManagedRealtimePcmApprovalError,
                    match="managed_realtime_pcm_approval_unverified",
                ):
                    approve()
            finally:
                db.admin.execute(
                    update,
                    (
                        Jsonb(original["evidence"]),
                        original["evidence_digest"],
                        cancel_auth["authorization_id"],
                    ),
                )
            assert ledger.count(_APPROVALS) == 0
            assert ledger.snapshot() == before_approval
            monkeypatch.setenv(
                "SPEECHNEXUS_QUALIFICATION_WRITER_DATABASE_URL", approver_dsn.get_secret_value()
            )
            arguments = _approval_arguments(tmp_path, ledger, full_path, cancel_path)
            probe_cli(arguments)
            assert json.loads(capsys.readouterr().out) == {
                "outcome": "committed",
                "approval_id": _APPROVAL,
            }
            approved = db.admin.execute(f"SELECT * FROM {_APPROVALS}").fetchall()
            assert len(approved) == 1 and approved[0]["approval_id"] == _APPROVAL
            facts = approved[0]["facts"]
            assert facts["qualified_capabilities"]["max_input_codepoints"] == len(PROBE_TEXT)
            assert facts["public_document"]["capabilities"]["max_input_codepoints"] == public_limit
            authority = facts["managed_realtime_pcm"]
            assert authority["observations"] == {
                evidence.mode: {
                    "authorization_id": authorization["authorization_id"],
                    "evidence_digest": canonical_digest(asdict(evidence)),
                }
                for authorization, evidence in ((full_auth, full), (cancel_auth, cancel))
            }
            assert facts["probe_evidence_digest"] == canonical_digest(authority)
            with _missing_observation(db, cancel_auth["authorization_id"]):
                probe_cli(arguments)
                assert json.loads(capsys.readouterr().out) == {
                    "outcome": "replayed",
                    "approval_id": _APPROVAL,
                }
            assert db.admin.execute(f"SELECT * FROM {_APPROVALS}").fetchall() == approved
            assert ledger.snapshot() == before_approval
            with observer_pool.connection() as conn:
                assert conn.execute(
                    "SELECT has_any_column_privilege(?, 'INSERT') AS allowed", (_APPROVALS,)
                ).fetchall() == [{"allowed": False}]
            _assert_cannot_write_managed_approval(
                observer_pool, approved[0], cancel_auth["authorization_id"]
            )

    with _role(db, "ordinary_recorder") as (recorder, recorder_dsn):
        for grant in operator_attestation_writer_grants(schema, recorder):
            db.admin.execute(grant)
        with speech_pool(recorder_dsn.get_secret_value(), schema=schema) as recorder_pool:
            _assert_cannot_write_managed_approval(
                recorder_pool, approved[0], cancel_auth["authorization_id"]
            )
    assert ledger.count(_APPROVALS) == 1

    with _publisher(db) as publisher:
        with _missing_observation(db, cancel_auth["authorization_id"]):
            with pytest.raises(BuiltinVoicePublicationRejectedError, match="capabilities_mismatch"):
                ledger.publish(publisher, approval_id=_APPROVAL)
            assert ledger.count("speech_builtin_voice_qualifications") == 0
        if binding_limit < len(PROBE_TEXT):
            document = facts["public_document"]
            overflow = facts | {
                "public_document": document
                | {
                    "capabilities": document["capabilities"]
                    | {"max_input_codepoints": binding_limit + 1}
                }
            }
            update_facts = f"UPDATE {_APPROVALS} SET facts=%s WHERE approval_id=%s"
            db.admin.execute(update_facts, (Jsonb(overflow), _APPROVAL))
            try:
                with pytest.raises(
                    BuiltinVoicePublicationRejectedError, match="capabilities_mismatch"
                ):
                    ledger.publish(publisher, approval_id=_APPROVAL)
                assert ledger.count("speech_builtin_voice_qualifications") == 0
            finally:
                db.admin.execute(update_facts, (Jsonb(facts), _APPROVAL))
        assert ledger.publish(publisher, approval_id=_APPROVAL) == {
            "status": "created",
            "voice_id": VOICE,
            "revision": REVISION,
        }

    session = public.create(setup.intent)
    assert session.plan.supports_public_tts
    assert session.plan.limits["input_credit_codepoints"] == public_limit
    scope = (setup.deployment_id, session.session_id, "public-approved-pcm")
    with _missing_observation(db, cancel_auth["authorization_id"]):
        with pytest.raises(SessionRejectedError, match="voice_not_published"):
            public.create(setup.intent)
        with pytest.raises(SessionRejectedError, match="policy_or_resource_disabled"):
            public.reserve_connection(*scope)
        assert ledger.snapshot() == before_approval

    stop = db.admin.execute(
        "SELECT evidence_digest FROM execution_stop_evidence WHERE submit_intent_id=%s",
        (cancel.submit_intent_id,),
    ).fetchone()
    assert stop == {"evidence_digest": cancel.stop_evidence_digest}
    update_stop = "UPDATE execution_stop_evidence SET evidence_digest=%s WHERE submit_intent_id=%s"
    conflicting_digest = canonical_digest(["different stop report", cancel.submit_intent_id])
    assert conflicting_digest != cancel.stop_evidence_digest
    db.admin.execute(update_stop, (conflicting_digest, cancel.submit_intent_id))
    try:
        with pytest.raises(SessionRejectedError, match="voice_not_published"):
            public.create(setup.intent)
        with pytest.raises(SessionRejectedError, match="policy_or_resource_disabled"):
            public.reserve_connection(*scope)
        assert ledger.snapshot() == before_approval
    finally:
        db.admin.execute(update_stop, (cancel.stop_evidence_digest, cancel.submit_intent_id))

    public.reserve_connection(*scope)
    (submit,) = build_realtime_submit_requests(public.read_stream_handoff(*scope))
    command = submit["command"]
    assert command["kind"] == "tts"
    assert command["parameters"]["audio_delivery"] == "chunked"
    assert command["text_stream"] is not None
    assert command["text_stream"]["stream_id"] == scope[2]
    assert submit["voice_revision_id"] == REVISION_ID
    assert submit["sample_rate_hz"] == 24_000


def test_legacy_controller_wav_publication_cannot_admit_realtime_pcm(
    database: Database, tmp_path: Path
) -> None:
    database.admin.execute(
        sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(database.schema))
    )
    ledger = _RealtimeLedger(database.admin, database.schema, realtime_voice_mode="complete")
    _seed_profile(database, ledger)
    _bound_profile_to_pcm_probe(database)
    for grant in realtime_session_grants(database.schema, database.role):
        database.admin.execute(grant)
    policy = TtsPolicy(
        POLICY,
        "Vivian",
        engine_format=TtsEngineFormat.PCM,
        language="en",
        max_audio_ms=1000,
        timeout_seconds=8,
    )
    recipe = tmp_path / "legacy-wav-binding.json"
    ledger.write_recipe(recipe, policy)
    setup = RealtimeTtsAdmission(
        database,
        load_realtime_tts_recipe(recipe),
        {
            "workspace_id": WORKSPACE,
            "modalities": ["tts"],
            "profile": _PROFILE,
            "models": {"tts": {"id": BINDING, "revision": BINDING_REVISION}},
            "voice": {"id": VOICE, "revision": REVISION},
        },
        policy,
    )
    probe_id = ledger.probe_authorization()
    facts = _probe_facts(ledger) | {"gateway_policy_digest": policy.digest}
    database.admin.execute(
        f"INSERT INTO {_APPROVALS} "
        "(approval_id,voice_id,revision,revision_id,binding_revision_id,source_approval_id,"
        "facts,expires_at,probe_authorization_id,result_intent) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            APPROVAL,
            VOICE,
            REVISION,
            REVISION_ID,
            BINDING_REVISION_ID,
            SOURCE,
            Jsonb(facts),
            ledger.expires_at,
            probe_id,
            Jsonb({}),
        ),
    )
    with _publisher(database) as publisher:
        assert ledger.publish(publisher)["status"] == "created"
    with pytest.raises(SessionRejectedError, match="voice_not_published"):
        setup.store().create(setup.intent)
    assert ledger.count("admission_leases") == 0
