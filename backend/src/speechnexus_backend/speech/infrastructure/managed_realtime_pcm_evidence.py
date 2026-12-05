"""Shared approval evidence for managed PCM publication and new admissions."""

from dataclasses import dataclass
from typing import Any, cast

from speechnexus_contracts.realtime_tts_qualification_probe import parse

from speechnexus_backend.speech.domain.builtin_voice_qualification import (
    MANAGED_PCM_VERIFIER,
    BuiltinVoiceFacts,
)
from speechnexus_backend.speech.domain.owners import REALTIME_TTS_POOL
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.runtime_intents import digest, identifier
from speechnexus_backend.speech.infrastructure.admission_recovery_sql import AdmissionCursor
from speechnexus_backend.speech.infrastructure.realtime_pcm_observation_schema import (
    ORIGINAL_PCM_STOP_COLUMNS,
    ORIGINAL_PCM_STOP_FROM,
    PCM_OBSERVATIONS,
)
from speechnexus_portable_sql.clock import ClockReader, now_us
from speechnexus_portable_sql.realtime_fence import (
    QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX,
    QUALIFICATION_REALTIME_SAMPLE_RATE_HZ,
)
from speechnexus_portable_sql.vendor import sql

_RUN_FIELDS = frozenset(
    {
        "authorization_id",
        "deployment_id",
        "session_id",
        "connection_id",
        "operation_id",
        "attempt_id",
        "expires_at_us",
        "mode",
        "text_event_digests",
    }
)
_QUALIFICATION_PINS = {
    "source_approval_id": "source_approval_id",
    "qualification_report_id": "report_id",
    "qualification_report_digest": "report_digest",
    "capacity_manifest_id": "manifest_id",
    "capacity_manifest_digest": "manifest_digest",
    "model_artifact_digest": "model_artifact_digest",
    "image_digest": "image_digest",
    "instance_id": "instance_id",
    "host_node_id": "host_node_id",
    "gateway_id": "gateway_id",
    "gateway_policy_revision_id": "policy_revision_id",
    "gateway_policy_digest": "gateway_policy_digest",
    "binding_id": "binding_id",
    "binding_revision_id": "binding_revision_id",
    "native_speaker_id": "native_speaker_id",
}


class ManagedPcmQualificationError(ValueError):
    """The managed PCM evidence cannot authorize this approval or placement."""


@dataclass(frozen=True, slots=True)
class ManagedPcmObservationPair:
    full_authorization: dict[str, Any]
    cancel_authorization: dict[str, Any]
    references: dict[str, Any]

    @property
    def evidence_digest(self) -> str:
        return canonical_digest(self.references)


def require_original_pcm_stop_facts(
    row: dict[str, Any] | None, *, full: bool, pcm_samples: int, output_ceiling_samples: int
) -> dict[str, Any]:
    """Check the native terminal and bounded media against the original released lease."""
    if (
        row is None
        or row["execution_state"] != ("succeeded" if full else "aborted")
        or row["cleanup_state"] != row["lease_cleanup"]
        or row["lease_cleanup"] != "complete"
        or row["lease_state"] != "released"
        or row["evidence_kind"] != "engine_terminal_response"
        or row["execution_stopped"] != 1
        or row["resources_released"] != 1
        or row["sample_rate_hz"] != QUALIFICATION_REALTIME_SAMPLE_RATE_HZ
        or row["hard_output_ceiling_samples"] != output_ceiling_samples
        or not 0 < pcm_samples <= row["generated_pcm_samples"] <= output_ceiling_samples
        or (full and pcm_samples != row["generated_pcm_samples"])
        or row["observed_at_us"] != row["terminated_at_us"]
        or row["budget_released_at_us"] is None
        or not 0 < row["observed_at_us"] <= row["budget_released_at_us"]
    ):
        raise ValueError("probe_original_stop_evidence_missing")
    digest(row["evidence_digest"])
    return row


def _read_original(
    row: dict[str, Any], expected_mode: str
) -> tuple[dict[str, Any], dict[str, str]]:
    auth: dict[str, Any] = dict(parse("RealtimeTtsQualificationAuthorization", row["intent"]))
    plan = auth["session_plan"]
    event = row["evidence"]
    if (
        type(event) is not dict
        or row["mode"] != expected_mode
        or auth["mode"] != expected_mode
        or event["mode"] != expected_mode
        or not auth["deployment_id"].startswith(QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX)
        or plan["effective_configuration"]["parameters"]["tts"]["language"] != "en"
        or plan["command"]["output"]
        != {
            "encoding": "pcm_s16le",
            "channels": 1,
            "sample_rate_hz": QUALIFICATION_REALTIME_SAMPLE_RATE_HZ,
        }
        or auth["installation_id"] != str(row["installation_id"])
        or any(
            auth[field] != row[field]
            for field in (
                "authorization_id",
                "source_approval_id",
                "voice_id",
                "operation_id",
                "attempt_id",
                "database",
                "schema",
                "voice_revision_id",
                "instance_id",
                "instance_generation",
                "fencing_token",
            )
        )
        or any(
            auth[field] != event[field]
            for field in (
                "session_id",
                "connection_id",
                "operation_id",
                "attempt_id",
            )
        )
        or any(
            event[field] != row[field]
            for field in (
                "submit_intent_id",
                "lease_id",
                "execution_state",
                "budget_released_at_us",
            )
        )
        or event["stopped_at_us"] != row["observed_at_us"]
        or event["stop_evidence_digest"] != row["evidence_digest"]
        or type(event["pcm_samples"]) is not int
        or event["budget_released_at_us"] > row["recorded_at_us"]
        or canonical_digest(event) != row["observation_digest"]
    ):
        raise ValueError("invalid managed PCM original")
    require_original_pcm_stop_facts(
        row,
        full=expected_mode == "full_pcm",
        pcm_samples=event["pcm_samples"],
        output_ceiling_samples=plan["limits"]["max_output_audio_ms"]
        * QUALIFICATION_REALTIME_SAMPLE_RATE_HZ
        // 1_000,
    )
    digest(event["pcm_sha256"])
    return auth, {
        "authorization_id": auth["authorization_id"],
        "evidence_digest": row["observation_digest"],
    }


def read_managed_pcm_pair(
    cursor: AdmissionCursor, full_authorization_id: str, cancel_authorization_id: str
) -> ManagedPcmObservationPair:
    """Read independent immutable observations and their common authorized placement."""
    identifier(full_authorization_id)
    identifier(cancel_authorization_id)
    cursor.execute(
        sql.SQL(
            "SELECT a.authorization_id,a.source_approval_id,a.voice_id,a.intent,"
            "r.operation_id,r.attempt_id,m.mode,m.submit_intent_id,m.evidence,"
            "m.evidence_digest AS observation_digest,m.recorded_at_us,s.voice_revision_id,"
            "l.instance_id,l.instance_generation,l.fencing_token,current_database() AS database,"
            "current_schema() AS schema,i.installation_id,{} FROM {}"
            "JOIN speech_builtin_voice_probe_admissions r "
            "ON r.operation_id=s.operation_id AND r.attempt_id=s.attempt_id "
            "JOIN speech_builtin_voice_probe_authorizations a USING (authorization_id) "
            "JOIN {} m USING (authorization_id) CROSS JOIN speech_publication_installation i "
            "WHERE s.submit_intent_id=m.submit_intent_id "
            "AND i.singleton IS TRUE AND a.authorization_id IN (?,?)"
        )
        .format(
            sql.SQL(ORIGINAL_PCM_STOP_COLUMNS),
            sql.SQL(ORIGINAL_PCM_STOP_FROM),
            sql.Identifier(PCM_OBSERVATIONS),
        )
        .as_string(),
        (full_authorization_id, cancel_authorization_id),
    )
    rows = cursor.fetchall()
    if len(rows) != 2:
        raise ManagedPcmQualificationError("managed_pcm_observations_missing")
    try:
        by_id = {row["authorization_id"]: row for row in rows}
        full, full_ref = _read_original(by_id[full_authorization_id], "full_pcm")
        cancel, cancel_ref = _read_original(
            by_id[cancel_authorization_id], "cancel_after_first_pcm"
        )
        if any(full[key] != cancel[key] for key in full.keys() - _RUN_FIELDS) or any(
            full[key] == cancel[key] for key in ("operation_id", "attempt_id", "session_id")
        ):
            raise ValueError("managed PCM observations disagree")
        return ManagedPcmObservationPair(
            full,
            cancel,
            {
                "fencing_token": str(full["fencing_token"]),
                "observations": {"full_pcm": full_ref, "cancel_after_first_pcm": cancel_ref},
            },
        )
    except KeyError, TypeError, ValueError, OverflowError, RecursionError:
        raise ManagedPcmQualificationError("managed_pcm_observations_mismatch") from None


def require_managed_pcm_qualification(
    cursor: AdmissionCursor, facts: dict[str, Any], *, voice_revision_id: str
) -> None:
    """Require the same two observations and active fenced placement for both readers."""
    try:
        BuiltinVoiceFacts(facts)
        if (facts["verifier_id"], facts["verifier_version"]) != MANAGED_PCM_VERIFIER:
            raise ValueError
        authority = facts["managed_realtime_pcm"]
        observations = authority["observations"]
        pair = read_managed_pcm_pair(
            cursor,
            observations["full_pcm"]["authorization_id"],
            observations["cancel_after_first_pcm"]["authorization_id"],
        )
        auth = pair.full_authorization
        document = facts["public_document"]
        if (
            pair.references != authority
            or pair.evidence_digest != facts["probe_evidence_digest"]
            or (document["voice_id"], document["revision"])
            != (auth["voice_id"], auth["voice_revision"])
            or auth["voice_revision_id"] != voice_revision_id
            or facts["generation"] != str(auth["instance_generation"])
            or any(facts[key] != auth[pin] for key, pin in _QUALIFICATION_PINS.items())
        ):
            raise ValueError
    except ManagedPcmQualificationError:
        raise
    except KeyError, TypeError, ValueError, OverflowError, RecursionError:
        raise ManagedPcmQualificationError("managed_pcm_qualification_mismatch") from None

    cursor.execute(
        "SELECT 1 AS active FROM runtime_instance_heads h "
        "JOIN engine_instances e ON e.instance_id=h.instance_id "
        "AND e.instance_generation=h.current_generation "
        "JOIN resource_pools p ON p.pool_id=e.pool_id "
        "WHERE h.current_stop_intent_id IS NULL AND e.pool_id=? "
        "AND e.instance_id=? AND e.instance_generation=? AND e.host_node_id=? AND e.gateway_id=? "
        "AND e.binding_revision_id=? AND e.manifest_id=? AND e.approved_template_id=? "
        "AND e.config_digest=? AND e.last_fencing_token=? "
        "AND e.management_mode='managed' AND e.loading_policy='resident' "
        "AND e.instance_state='ready' AND e.base_budget_kind='steady' "
        "AND p.pool_state='active' AND p.owner_state='active' "
        "AND p.owner_id IS NOT NULL "
        "AND p.fencing_token=e.last_fencing_token AND p.owner_expires_at_us>?",
        (
            REALTIME_TTS_POOL,
            auth["instance_id"],
            auth["instance_generation"],
            auth["host_node_id"],
            auth["gateway_id"],
            auth["binding_revision_id"],
            auth["manifest_id"],
            auth["template_id"],
            auth["template_config_digest"],
            auth["fencing_token"],
            now_us(cast(ClockReader, cursor)),
        ),
    )
    if cursor.fetchall() != [{"active": 1}]:
        raise ManagedPcmQualificationError("managed_pcm_placement_changed")
