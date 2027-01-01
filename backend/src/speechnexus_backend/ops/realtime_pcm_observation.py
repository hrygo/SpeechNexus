"""Persist PCM observed by the trusted process on the original private TLS stream."""

import asyncio
from dataclasses import asdict
from math import isfinite
from typing import Any, cast

from speechnexus_backend.ops.realtime_qualification_probe import (
    RealtimePcmProbeEvidence,
    RealtimeQualificationProbe,
    RealtimeQualificationProbeError,
    read_original_pcm_observation_facts,
    require_original_pcm_stop,
    run_probe,
)
from speechnexus_backend.speech.application.realtime_session_cleanup import RealtimeSessionCleanup
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.publications import PublicationUnavailableError
from speechnexus_backend.speech.domain.realtime_sessions import (
    SessionOutcomeUnknownError,
    SessionRejectedError,
)
from speechnexus_backend.speech.domain.runtime_intents import digest, identifier
from speechnexus_backend.speech.infrastructure.admission_recovery_sql import AdmissionCursor
from speechnexus_backend.speech.infrastructure.gateway_realtime_stream import (
    GatewayRealtimeStreamClient,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool
from speechnexus_backend.speech.infrastructure.publications_postgres import PostgresPublications
from speechnexus_backend.speech.infrastructure.qualification_admission_grants import (
    PCM_OBSERVATION_COLUMNS,
    PCM_OBSERVATIONS,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
)
from speechnexus_portable_sql.clock import ClockReader, now_us
from speechnexus_portable_sql.contract import ListMarker
from speechnexus_portable_sql.transaction import insert_if_absent
from speechnexus_portable_sql.vendor import Jsonb, sql

_TABLE = sql.Identifier(PCM_OBSERVATIONS)
_COLUMNS = sql.SQL(", ").join(sql.Identifier(column) for column in PCM_OBSERVATION_COLUMNS)
_VALUES = sql.SQL(", ").join(sql.SQL("?") for _ in PCM_OBSERVATION_COLUMNS)
_SELECT_OBSERVATION = (
    sql.SQL("SELECT {} FROM {} WHERE authorization_id=?").format(_COLUMNS, _TABLE).as_string()
)
_INSERT_OBSERVATION = (
    sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(_TABLE, _COLUMNS, _VALUES).as_string()
)


class RealtimePcmObservationUnknownError(RealtimeQualificationProbeError):
    """The original probe has no verifiable durable media receipt yet."""

    def __init__(self) -> None:
        super().__init__("probe_pcm_observation_unknown")


def _require_approved(cursor: AdmissionCursor, probe: RealtimeQualificationProbe) -> None:
    try:
        probe._require_approved(cursor)
    except SessionRejectedError:
        raise RealtimeQualificationProbeError(
            "probe_pcm_observation_authority_unverified"
        ) from None


def _validate_original(
    cursor: AdmissionCursor, probe: RealtimeQualificationProbe, evidence: RealtimePcmProbeEvidence
) -> None:
    try:
        for value in (evidence.lease_id, evidence.submit_intent_id):
            identifier(value)
        digest(evidence.pcm_sha256)
        if (
            (evidence.mode, evidence.session_id, evidence.connection_id)
            != (probe.mode, probe.session_id, probe.connection_id)
            or (evidence.operation_id, evidence.attempt_id)
            != (probe._identity.operation_id, probe._identity.attempt_id)
            or type(evidence.pcm_samples) is not int
            or type(evidence.first_pcm_latency_ms) not in (int, float)
            or not isfinite(evidence.first_pcm_latency_ms)
            or evidence.first_pcm_latency_ms < 0
            or type(evidence.stopped_at_us) is not int
            or type(evidence.budget_released_at_us) is not int
        ):
            raise ValueError
        facts = require_original_pcm_stop(
            probe,
            read_original_pcm_observation_facts(cursor, probe, evidence.submit_intent_id),
            evidence.pcm_samples,
        )
        if (
            facts["lease_id"] != evidence.lease_id
            or facts["execution_state"] != evidence.execution_state
            or facts["evidence_digest"] != evidence.stop_evidence_digest
            or facts["observed_at_us"] != evidence.stopped_at_us
            or facts["budget_released_at_us"] != evidence.budget_released_at_us
        ):
            raise ValueError
    except KeyError, TypeError, ValueError, OverflowError:
        raise RealtimeQualificationProbeError("probe_pcm_observation_unverified") from None


def _read_observation(
    cursor: AdmissionCursor, probe: RealtimeQualificationProbe
) -> RealtimePcmProbeEvidence | None:
    cursor.execute(_SELECT_OBSERVATION, (probe.authorization_id,))
    rows = cursor.fetchall()
    if not rows:
        return None
    try:
        (row,) = rows
        document = row["evidence"]
        evidence = RealtimePcmProbeEvidence(**document)
        if (
            (row["mode"], row["submit_intent_id"]) != (evidence.mode, evidence.submit_intent_id)
            or canonical_digest(document) != row["evidence_digest"]
            or type(row["recorded_at_us"]) is not int
            or row["recorded_at_us"] < evidence.budget_released_at_us
        ):
            raise ValueError
    except KeyError, TypeError, ValueError, OverflowError:
        raise RealtimeQualificationProbeError("probe_pcm_observation_unverified") from None
    _validate_original(cursor, probe, evidence)
    return evidence


def _require_writer_permissions(cursor: AdmissionCursor, probe: RealtimeQualificationProbe) -> None:
    cursor.execute(
        "SELECT count(*) AS column_count, "
        "pg_catalog.bool_and(COALESCE("
        "pg_catalog.has_column_privilege(c.oid,a.attnum,'INSERT'),false)) "
        "AS can_insert FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid "
        "WHERE n.nspname=pg_catalog.current_schema() AND c.relname=? "
        "AND a.attnum>0 AND NOT a.attisdropped AND a.attname IN (?)",
        (PCM_OBSERVATIONS, ListMarker(PCM_OBSERVATION_COLUMNS)),
    )
    if cursor.fetchall() != [{"column_count": len(PCM_OBSERVATION_COLUMNS), "can_insert": True}]:
        raise RealtimeQualificationProbeError("probe_pcm_observation_writer_unavailable")
    # PostgreSQL checks SELECT privileges even when the original query finds no submit.
    read_original_pcm_observation_facts(cursor, probe, "")


def query_probe_observation(
    probe: RealtimeQualificationProbe, writer_pool: SpeechPool, *, verify_writer: bool = False
) -> RealtimePcmProbeEvidence | None:
    """Read the exact original receipt, optionally checking a missing receipt is writable."""

    def read(cursor: AdmissionCursor) -> RealtimePcmProbeEvidence | None:
        _require_approved(cursor, probe)
        original = _read_observation(cursor, probe)
        if original is None and verify_writer:
            _require_writer_permissions(cursor, probe)
        return original

    try:
        return PostgresPublications(writer_pool)._run(
            read, read_only=True, repeatable_read=True, preserve=(RealtimeQualificationProbeError,)
        )
    except PublicationUnavailableError:
        if not verify_writer:
            raise
        raise RealtimeQualificationProbeError("probe_pcm_observation_writer_unavailable") from None


def _record_observation(
    probe: RealtimeQualificationProbe,
    writer_pool: SpeechPool,
    evidence: RealtimePcmProbeEvidence,
) -> RealtimePcmProbeEvidence:
    def write(cursor: AdmissionCursor) -> RealtimePcmProbeEvidence:
        _require_approved(cursor, probe)
        saved = _read_observation(cursor, probe)
        if saved is None:
            _validate_original(cursor, probe, evidence)
            document: dict[str, Any] = asdict(evidence)
            recorded_at_us = now_us(cast(ClockReader, cursor))
            if recorded_at_us < evidence.budget_released_at_us:
                raise RealtimeQualificationProbeError("probe_pcm_observation_unverified")
            insert_if_absent(
                cursor,
                _INSERT_OBSERVATION,
                (
                    probe.authorization_id,
                    evidence.mode,
                    evidence.submit_intent_id,
                    Jsonb(document),
                    canonical_digest(document),
                    recorded_at_us,
                ),
            )
            saved = _read_observation(cursor, probe)
        if saved != evidence:
            raise RealtimeQualificationProbeError("probe_pcm_observation_conflict")
        return saved

    return PostgresPublications(writer_pool)._run(
        write, preserve=(RealtimeQualificationProbeError,)
    )


async def _recover_observation(
    probe: RealtimeQualificationProbe, writer_pool: SpeechPool
) -> RealtimePcmProbeEvidence:
    try:
        evidence = await asyncio.to_thread(query_probe_observation, probe, writer_pool)
    except PublicationUnavailableError:
        raise RealtimePcmObservationUnknownError from None
    if evidence is None:
        raise RealtimePcmObservationUnknownError
    return evidence


async def observe_probe(
    probe: RealtimeQualificationProbe,
    admission_store: PostgresRealtimeSessions,
    client: GatewayRealtimeStreamClient,
    cleanup: RealtimeSessionCleanup,
    writer_pool: SpeechPool,
) -> RealtimePcmProbeEvidence:
    """Observe only the original stream and persist evidence through the writer identity."""
    original = await asyncio.to_thread(
        query_probe_observation, probe, writer_pool, verify_writer=True
    )
    if original is not None:
        return original
    try:
        observed = await run_probe(probe, admission_store, client, cleanup)
    except SessionOutcomeUnknownError:
        return await _recover_observation(probe, writer_pool)
    except RealtimeQualificationProbeError as error:
        if str(error) != "probe_replayed_query_original":
            raise
        return await _recover_observation(probe, writer_pool)
    try:
        return await asyncio.to_thread(_record_observation, probe, writer_pool, observed)
    except PublicationUnavailableError:
        recovered = await _recover_observation(probe, writer_pool)
        if recovered != observed:
            raise RealtimeQualificationProbeError("probe_pcm_observation_conflict") from None
        return recovered
