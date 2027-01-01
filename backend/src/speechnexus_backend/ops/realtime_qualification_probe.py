"""Bind one authorized private PCM probe to the ordinary realtime admission."""

import asyncio
import hashlib
from collections.abc import Callable, Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic_ns
from typing import Any, cast
from uuid import UUID

from speechnexus_contracts.execution_models import SubmitExecutionRequest
from speechnexus_contracts.realtime_tts_qualification_probe import parse

from speechnexus_backend.speech.application.realtime_public_stream import RealtimeOutputPcm
from speechnexus_backend.speech.application.realtime_session_cleanup import RealtimeSessionCleanup
from speechnexus_backend.speech.domain.admission import AdmissionIdentity, AdmitRecipe
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    CancelMode,
    RealtimeSession,
    RealtimeStreamHandoff,
    SessionConflictError,
    SessionCreateIntent,
    SessionNotFoundError,
    SessionPlan,
    SessionRejectedError,
)
from speechnexus_backend.speech.domain.runtime_intents import integer
from speechnexus_backend.speech.infrastructure.admission_codec import PreparedAdmission
from speechnexus_backend.speech.infrastructure.admission_recovery_sql import AdmissionCursor
from speechnexus_backend.speech.infrastructure.gateway_realtime_stream import (
    GatewayRealtimeStreamClient,
    GatewayRealtimeStreamError,
)
from speechnexus_backend.speech.infrastructure.managed_realtime_pcm_evidence import (
    require_original_pcm_stop_facts,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool
from speechnexus_backend.speech.infrastructure.qualification_readiness import (
    require_qualification_readiness,
)
from speechnexus_backend.speech.infrastructure.realtime_admission_facts_postgres import (
    PostgresRealtimeAdmissionPlanner,
)
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    ApprovedRealtimeRecipe,
    RealtimeInstanceFact,
    matches_realtime_plan,
    realtime_admission_identity,
)
from speechnexus_backend.speech.infrastructure.realtime_pcm_observation_schema import (
    ORIGINAL_PCM_STOP_COLUMNS,
    ORIGINAL_PCM_STOP_FROM,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
    SpeechCursor,
)
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_submit_requests
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    REALTIME_TTS_QUALIFICATION_PROFILE_VIEW,
)
from speechnexus_portable_sql.clock import ClockReader, now_us
from speechnexus_portable_sql.realtime_fence import (
    QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX,
    QUALIFICATION_REALTIME_PROBE_TEXT,
    QUALIFICATION_REALTIME_SAMPLE_RATE_HZ,
    QUALIFICATION_REALTIME_TERMINAL_EVENTS,
)
from speechnexus_portable_sql.vendor import sql

PROBE_TEXT = QUALIFICATION_REALTIME_PROBE_TEXT
MAX_AUDIO_MS = 10_000
PROBE_SECONDS = 60
CLEANUP_SECONDS = 12
SAMPLE_RATE_HZ = QUALIFICATION_REALTIME_SAMPLE_RATE_HZ
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def probe_text_event_digests(mode: str) -> list[str]:
    return [
        canonical_digest(["stream.text.append", 0, 0, PROBE_TEXT]),
        canonical_digest([QUALIFICATION_REALTIME_TERMINAL_EVENTS[mode], 1, len(PROBE_TEXT), ""]),
    ]


class RealtimeQualificationProbe:
    """Recover an approved session and permit only its fixed TTS preparation."""

    def __init__(self, authorization: dict[str, Any], recipe: ApprovedRealtimeRecipe) -> None:
        auth = parse("RealtimeTtsQualificationAuthorization", deepcopy(authorization))
        self.authorization_id: str = auth["authorization_id"]
        self.deployment_id: str = auth["deployment_id"]
        self.workspace_id: str = auth["workspace_id"]
        self.session_id: str = auth["session_id"]
        self.connection_id: str = auth["connection_id"]
        self.mode: str = auth["mode"]
        self.create_key_digest = canonical_digest([auth["purpose"], self.authorization_id])
        self._auth = auth
        self._recipe = recipe
        self._plan = SessionPlan(**auth["session_plan"])
        self._identity = AdmissionIdentity(auth["operation_id"], auth["attempt_id"])
        self._planner = PostgresRealtimeAdmissionPlanner((recipe,), max_command_bytes=65_536)
        self._verify_intent()

    def _verify_intent(self) -> None:
        auth, plan, recipe = self._auth, self._plan, self._recipe
        tts = recipe.tts
        if (
            tts is None
            or not self.deployment_id.startswith(QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX)
            or auth["text_event_digests"] != probe_text_event_digests(self.mode)
            or not matches_realtime_plan(self.workspace_id, plan, recipe)
        ):
            raise ValueError("probe recipe or text differs from the authorization")
        (placement,) = recipe.stage_pins
        (stage,) = recipe.approved.stages
        (release,) = recipe.release.stage_pins
        binding = stage.runtime_plan.binding
        expected = {
            "binding_revision_id": binding.binding_revision_id,
            "manifest_id": recipe.release.manifest_id,
            "manifest_digest": recipe.release.manifest_digest,
            "report_id": recipe.release.report_id,
            "report_digest": recipe.release.report_digest,
            "policy_revision_id": recipe.approved.policy_revision_id,
            "gateway_policy_digest": tts.gateway_policy_digest,
            "voice_id": tts.voice_id,
            "voice_revision": tts.voice_revision,
            "voice_revision_id": tts.voice_revision_id,
            "host_node_id": binding.target_node_id,
            "gateway_id": binding.gateway_id,
            "instance_id": placement.instance_id,
            "template_id": binding.approved_template_id,
            "template_config_digest": binding.config_digest,
            "model_artifact_digest": release.model_digest,
            "image_digest": release.image_digest,
        }
        limits = plan.limits
        integer(limits["max_output_audio_ms"], minimum=1, maximum=MAX_AUDIO_MS)
        integer(limits["max_session_duration_ms"], minimum=1, maximum=PROBE_SECONDS * 1_000)
        integer(limits["input_credit_codepoints"], minimum=len(PROBE_TEXT))
        authorization_fields: Mapping[str, object] = auth
        if any(
            authorization_fields[key] != value for key, value in expected.items()
        ) or plan.command["output"] != {
            "encoding": "pcm_s16le",
            "channels": 1,
            "sample_rate_hz": SAMPLE_RATE_HZ,
        }:
            raise ValueError("probe authority differs from the resident runtime or PCM limits")
        session = RealtimeSession(
            self.session_id,
            self.deployment_id,
            self.workspace_id,
            _EPOCH,
            _EPOCH + timedelta(seconds=PROBE_SECONDS),
            plan,
            "created",
        )
        if realtime_admission_identity(session, self.connection_id) != self._identity:
            raise ValueError("probe operation does not match its original session and connection")

    def create_intent(self) -> SessionCreateIntent:
        request = {"authorization_id": self.authorization_id, "mode": self.mode}
        return SessionCreateIntent(
            self.deployment_id,
            self.workspace_id,
            self.create_key_digest,
            canonical_digest(request),
            PROBE_SECONDS,
            request,
        )

    def session_store(self, pool: SpeechPool) -> PostgresRealtimeSessions:
        return PostgresRealtimeSessions(
            pool,
            resolve=self._resolve,
            prepare_connection=self._prepare,
            qualification_probe=self,
        )

    def _resolve(self, cursor: SpeechCursor, intent: SessionCreateIntent) -> SessionPlan:
        if intent != self.create_intent():
            raise SessionConflictError
        self._require_approved(cursor)
        self._require_source(cursor, now_us(cursor))
        return deepcopy(self._plan)

    def _prepare(
        self, cursor: SpeechCursor, session: RealtimeSession, connection_id: str
    ) -> AdmitRecipe:
        if session.plan != self._plan:
            raise SessionConflictError
        return self._planner.prepare_probe(
            cursor, session, connection_id, require_voice=self._require_voice
        )

    def _require_voice(
        self,
        cursor: AdmissionCursor,
        recipe: ApprovedRealtimeRecipe,
        plan: SessionPlan,
        instance: RealtimeInstanceFact,
    ) -> int:
        if (
            recipe != self._recipe
            or plan != self._plan
            or (instance.instance_id, instance.generation)
            != (self._auth["instance_id"], self._auth["instance_generation"])
        ):
            raise SessionRejectedError("policy_or_resource_disabled")
        self._require_approved(cursor)
        self._require_source(cursor, now_us(cast(ClockReader, cursor)))
        return self._auth["expires_at_us"]

    def record_admission(
        self,
        cursor: SpeechCursor,
        session: RealtimeSession,
        prepared: PreparedAdmission,
        *,
        clock: Callable[[], int],
    ) -> None:
        request = prepared.command.request
        if (
            request.identity != self._identity
            or session.plan != self._plan
            or tuple(a.fencing_token for a in request.authorities) != (self._auth["fencing_token"],)
        ):
            raise SessionConflictError
        cursor.execute(
            "INSERT INTO speech_builtin_voice_probe_admissions "
            "(authorization_id, operation_id, attempt_id, request_digest) VALUES (?,?,?,?)",
            (
                self.authorization_id,
                self._identity.operation_id,
                self._identity.attempt_id,
                prepared.request_digest,
            ),
        )
        try:
            require_qualification_readiness(
                cursor, self._auth, clock=clock, fencing_token=self._auth["fencing_token"]
            )
        except KeyError, TypeError, ValueError:
            raise SessionRejectedError("policy_or_resource_disabled") from None
        self._require_source(cursor, clock())

    def verify_replay(
        self, cursor: SpeechCursor, identity: AdmissionIdentity, request_digest: str
    ) -> None:
        self._require_approved(cursor)
        cursor.execute(
            "SELECT 1 FROM speech_builtin_voice_probe_admissions "
            "WHERE authorization_id=? AND operation_id=? AND attempt_id=? AND request_digest=?",
            (self.authorization_id, identity.operation_id, identity.attempt_id, request_digest),
        )
        if identity != self._identity or len(cursor.fetchall()) != 1:
            raise SessionConflictError

    def _require_approved(self, cursor: AdmissionCursor) -> None:
        installation_id = self._auth["installation_id"]
        try:
            installation_uuid = UUID(installation_id)
        except ValueError:
            raise SessionRejectedError("policy_or_resource_disabled") from None
        if str(installation_uuid) != installation_id:
            raise SessionRejectedError("policy_or_resource_disabled")
        cursor.execute(
            "SELECT a.intent FROM speech_builtin_voice_probe_authorizations a "
            "CROSS JOIN speech_publication_installation i "
            "WHERE a.authorization_id=? AND a.source_approval_id=? AND a.voice_id=? "
            "AND i.singleton IS TRUE AND current_database()=? AND current_schema()=? "
            "AND i.installation_id=?",
            (
                self.authorization_id,
                self._auth["source_approval_id"],
                self._auth["voice_id"],
                self._auth["database"],
                self._auth["schema"],
                installation_uuid,
            ),
        )
        if cursor.fetchall() != [{"intent": self._auth}]:
            raise SessionRejectedError("policy_or_resource_disabled")

    def _require_source(self, cursor: AdmissionCursor, observed: int) -> None:
        expires = self._auth["expires_at_us"]
        if not observed < expires:
            raise SessionRejectedError("policy_or_resource_disabled")
        cursor.execute(
            "SELECT s.source_approval_id FROM speech_builtin_voice_source_approvals s "
            "WHERE s.source_approval_id=? AND s.voice_id=? AND s.native_speaker_id=? "
            "AND s.expires_at >= ? AND NOT EXISTS "
            "(SELECT 1 FROM speech_builtin_voice_source_revocations r "
            "WHERE r.source_approval_id=s.source_approval_id)",
            (
                self._auth["source_approval_id"],
                self._auth["voice_id"],
                self._auth["native_speaker_id"],
                _EPOCH + timedelta(microseconds=expires),
            ),
        )
        if len(cursor.fetchall()) != 1:
            raise SessionRejectedError("policy_or_resource_disabled")

    @property
    def output_ceiling_samples(self) -> int:
        return integer(self._plan.limits["max_output_audio_ms"]) * SAMPLE_RATE_HZ // 1_000


class RealtimeQualificationProbeError(ValueError):
    """A private qualification run lacks an exact original outcome."""


@dataclass(frozen=True, slots=True)
class RealtimePcmProbeEvidence:
    mode: str
    session_id: str
    connection_id: str
    operation_id: str
    attempt_id: str
    lease_id: str
    submit_intent_id: str
    pcm_samples: int
    pcm_sha256: str
    first_pcm_latency_ms: float
    execution_state: str
    stop_evidence_digest: str
    stopped_at_us: int
    budget_released_at_us: int


@dataclass(frozen=True, slots=True)
class _PcmCapture:
    samples: int
    digest: str
    first_pcm_latency_ms: float


async def run_probe(
    probe: RealtimeQualificationProbe,
    store: PostgresRealtimeSessions,
    client: GatewayRealtimeStreamClient,
    cleanup: RealtimeSessionCleanup,
) -> RealtimePcmProbeEvidence:
    """Start the original once and require both media and durable retirement evidence."""
    await asyncio.to_thread(store.create, probe.create_intent())
    scope = probe.deployment_id, probe.session_id, probe.connection_id
    _, created = await asyncio.to_thread(store.reserve_probe_connection, *scope)
    if not created:
        raise RealtimeQualificationProbeError("probe_replayed_query_original")
    try:
        handoff = await asyncio.to_thread(store.read_stream_handoff, *scope)
        (submit,) = build_realtime_submit_requests(handoff)
        async with asyncio.timeout(PROBE_SECONDS):
            media = await _capture(probe, store, client, handoff)
        if probe.mode == "full_pcm":
            await _request_close(probe, store, "drain")
    except Exception, asyncio.CancelledError:
        await _request_close(probe, store, "abort")
        await _settle(probe, cleanup)
        raise
    await _settle(probe, cleanup)
    return await asyncio.to_thread(_read_evidence, probe, store, submit, media)


async def _capture(
    probe: RealtimeQualificationProbe,
    store: PostgresRealtimeSessions,
    client: GatewayRealtimeStreamClient,
    handoff: RealtimeStreamHandoff,
) -> _PcmCapture:
    audio_hash = hashlib.sha256()
    samples = 0
    first_pcm: float | None = None
    cancel = probe.mode == "cancel_after_first_pcm"
    async with client.open(handoff) as stream:
        initial_credit = stream.opened["output_credit_samples"]
        ceiling = probe.output_ceiling_samples
        if not 0 < initial_credit <= ceiling:
            raise RealtimeQualificationProbeError("probe_pcm_credit_invalid")
        await stream.append_text(0, 0, PROBE_TEXT)
        start = monotonic_ns()
        if cancel:
            await stream.commit_text(1, len(PROBE_TEXT))
        else:
            await stream.finish_text(1, len(PROBE_TEXT))
        while (event := await stream.receive_tts()) is not None:
            if not isinstance(event, RealtimeOutputPcm):
                if event["type"] == "stream.error":
                    raise RealtimeQualificationProbeError("probe_stream_rejected")
                continue
            count, trailing = divmod(len(event.pcm), 2)
            if (
                event.start_sample != samples
                or trailing
                or not 0 < count <= ceiling - samples
                or (samples == 0 and _wav_header(event.pcm))
            ):
                raise RealtimeQualificationProbeError("probe_pcm_invalid")
            samples += count
            audio_hash.update(event.pcm)
            if first_pcm is None and any(event.pcm):
                first_pcm = (monotonic_ns() - start) / 1_000_000
                if cancel:
                    await _request_close(probe, store, "abort")
                    with suppress(GatewayRealtimeStreamError):
                        await stream.close("abort")
                    break
            await stream.acknowledge_output(samples, min(ceiling, initial_credit + samples))
        else:
            if cancel:
                raise RealtimeQualificationProbeError("probe_stream_ended_before_cancel")
    if first_pcm is None:
        raise RealtimeQualificationProbeError("probe_pcm_empty_or_silent")
    return _PcmCapture(samples, "sha256:" + audio_hash.hexdigest(), first_pcm)


def _wav_header(pcm: bytes) -> bool:
    return pcm[:4] in (b"RIFF", b"RIFX", b"RF64") and pcm[8:12] == b"WAVE"


async def _request_close(
    probe: RealtimeQualificationProbe, store: PostgresRealtimeSessions, mode: CancelMode
) -> None:
    key = canonical_digest([probe.authorization_id, probe.session_id, mode])
    await asyncio.to_thread(store.cancel, probe.deployment_id, probe.session_id, mode, key)


async def _settle(probe: RealtimeQualificationProbe, cleanup: RealtimeSessionCleanup) -> None:
    try:
        async with asyncio.timeout(CLEANUP_SECONDS):
            while True:
                sweep = await asyncio.to_thread(cleanup.run_session, probe.session_id)
                if sweep.decision == "settled":
                    return
                await asyncio.sleep(0.2)
    except TimeoutError:
        raise RealtimeQualificationProbeError("probe_original_cleanup_unsettled") from None


def _original_stop_row(
    store: PostgresRealtimeSessions,
    submit: SubmitExecutionRequest,
) -> dict[str, Any] | None:
    with store._transaction(write=False, snapshot=True) as connection:
        return connection.execute(
            _ORIGINAL_STOP_FACTS
            + "WHERE s.submit_intent_id=? AND s.lease_id=? AND s.operation_id=? "
            "AND s.attempt_id=? AND s.command_digest=? "
            "AND l.instance_id=? AND l.instance_generation=? AND l.fencing_token=?",
            (
                submit["submit_intent_id"],
                submit["lease_id"],
                submit["operation_id"],
                submit["attempt_id"],
                submit["command_digest"],
                submit["instance_id"],
                submit["instance_generation"],
                submit["fencing_token"],
            ),
        ).fetchone()


_ORIGINAL_STOP_FACTS = (
    sql.SQL("SELECT {} FROM {}")
    .format(sql.SQL(ORIGINAL_PCM_STOP_COLUMNS), sql.SQL(ORIGINAL_PCM_STOP_FROM))
    .as_string()
)
_QUALIFICATION_PROFILE_JOIN = (
    sql.SQL("JOIN {} v ON v.lease_id=l.lease_id ")
    .format(sql.Identifier(REALTIME_TTS_QUALIFICATION_PROFILE_VIEW))
    .as_string()
)


def read_original_pcm_observation_facts(
    cursor: AdmissionCursor, probe: RealtimeQualificationProbe, submit_intent_id: str
) -> dict[str, Any] | None:
    """Require the verified private profile and settled closure for the same receipt."""
    cursor.execute(
        _ORIGINAL_STOP_FACTS
        + _QUALIFICATION_PROFILE_JOIN
        + "JOIN speech_builtin_voice_probe_admissions r "
        "ON r.operation_id=s.operation_id AND r.attempt_id=s.attempt_id "
        "JOIN speech_realtime_session_connections p "
        "ON p.operation_id=r.operation_id AND p.attempt_id=r.attempt_id "
        "AND p.admission_request_digest=r.request_digest "
        "JOIN speech_realtime_session_closures c "
        "ON c.deployment_id=p.deployment_id AND c.session_id=p.session_id "
        "WHERE r.authorization_id=? AND s.submit_intent_id=? "
        "AND r.operation_id=? AND r.attempt_id=? "
        "AND p.deployment_id=? AND p.session_id=? AND p.connection_id=? "
        "AND s.command_digest=v.command_digest AND s.voice_revision_id=v.voice_revision_id "
        "AND v.terminal_text_kind=? AND c.close_mode=? AND c.settled_at IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM gateway_realtime_tts_units u "
        "WHERE u.submit_intent_id=s.submit_intent_id AND u.stream_id=p.connection_id "
        "AND u.stream_epoch=p.stream_epoch AND u.start_sample=0)",
        (
            probe.authorization_id,
            submit_intent_id,
            probe._identity.operation_id,
            probe._identity.attempt_id,
            probe.deployment_id,
            probe.session_id,
            probe.connection_id,
            QUALIFICATION_REALTIME_TERMINAL_EVENTS[probe.mode],
            "drain" if probe.mode == "full_pcm" else "abort",
        ),
    )
    rows = cursor.fetchall()
    return rows[0] if len(rows) == 1 else None


def query_probe(
    probe: RealtimeQualificationProbe, store: PostgresRealtimeSessions
) -> dict[str, Any]:
    """Read the original receipt and settlement, including after authorization expiry."""
    with (
        store._transaction(write=False, snapshot=True) as connection,
        connection.cursor() as cursor,
    ):
        probe._require_approved(cursor)
    result: dict[str, Any] = {
        "authorization_id": probe.authorization_id,
        "session_id": probe.session_id,
        "connection_id": probe.connection_id,
        "operation_id": probe._identity.operation_id,
        "attempt_id": probe._identity.attempt_id,
    }
    try:
        session = store.get(probe.deployment_id, probe.session_id)
    except SessionNotFoundError:
        return {**result, "status": "uncreated"}
    result["status"] = session.status
    result["cleanup_complete"] = session.cleanup_complete
    if not session.public_operations:
        return result
    handoff = store.read_stream_handoff(probe.deployment_id, probe.session_id, probe.connection_id)
    (submit,) = build_realtime_submit_requests(handoff)
    result["lease_id"] = submit["lease_id"]
    result["submit_intent_id"] = submit["submit_intent_id"]
    row = _original_stop_row(store, submit)
    if row is not None:
        result.update(
            execution_state=row["execution_state"],
            lease_state=row["lease_state"],
            generated_pcm_samples=row["generated_pcm_samples"],
            stop_evidence_digest=row["evidence_digest"],
            stopped_at_us=row["observed_at_us"],
            budget_released_at_us=row["budget_released_at_us"],
        )
    return result


def require_original_pcm_stop(
    probe: RealtimeQualificationProbe,
    row: dict[str, Any] | None,
    pcm_samples: int,
) -> dict[str, Any]:
    """Check the original terminal and bounded media against its released lease."""
    try:
        return require_original_pcm_stop_facts(
            row,
            full=probe.mode == "full_pcm",
            pcm_samples=pcm_samples,
            output_ceiling_samples=probe.output_ceiling_samples,
        )
    except (TypeError, ValueError, KeyError) as exc:
        raise RealtimeQualificationProbeError("probe_original_stop_evidence_missing") from exc


def _read_evidence(
    probe: RealtimeQualificationProbe,
    store: PostgresRealtimeSessions,
    submit: SubmitExecutionRequest,
    media: _PcmCapture,
) -> RealtimePcmProbeEvidence:
    row = require_original_pcm_stop(probe, _original_stop_row(store, submit), media.samples)
    return RealtimePcmProbeEvidence(
        mode=probe.mode,
        session_id=probe.session_id,
        connection_id=probe.connection_id,
        operation_id=submit["operation_id"],
        attempt_id=submit["attempt_id"],
        lease_id=submit["lease_id"],
        submit_intent_id=submit["submit_intent_id"],
        pcm_samples=media.samples,
        pcm_sha256=media.digest,
        first_pcm_latency_ms=media.first_pcm_latency_ms,
        execution_state=row["execution_state"],
        stop_evidence_digest=row["evidence_digest"],
        stopped_at_us=row["observed_at_us"],
        budget_released_at_us=row["budget_released_at_us"],
    )
