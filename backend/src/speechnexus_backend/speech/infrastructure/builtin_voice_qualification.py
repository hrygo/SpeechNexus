"""Fail-closed lookup of independently approved builtin voice publications.

The caller holds the voice catalogue keyed lock in its admission transaction.
This module never creates or updates qualification evidence.
"""

import logging
from datetime import UTC, datetime
from typing import Any, cast

from speechnexus_contracts import ContractValidationError
from speechnexus_contracts.voice_catalogue_http import validate_response

from speechnexus_backend.speech.domain.admission import AdmissionRejectedError
from speechnexus_backend.speech.domain.builtin_voice_qualification import (
    MANAGED_PCM_VERIFIER,
    BuiltinVoiceFacts,
)
from speechnexus_backend.speech.infrastructure.managed_realtime_pcm_evidence import (
    require_managed_pcm_qualification,
)
from speechnexus_backend.speech.infrastructure.publications_sql import PublicationCursor
from speechnexus_backend.speech.infrastructure.qualification_source_evidence import (
    SOURCE_UNVERIFIED,
    STATE_EVIDENCED,
    qualification_source_state_sql,
    source_refusal_detail,
)
from speechnexus_portable_sql.clock import ClockReader, now_us, to_epoch_us

_LOGGER = logging.getLogger(__name__)

BUILTIN_VOICE_ADMISSION_READ_COLUMNS = {
    "speech_builtin_voice_qualifications": frozenset(
        {
            "voice_id",
            "revision",
            "revision_id",
            "binding_revision_id",
            "approval_id",
            "document",
            "native_speaker_id",
        }
    ),
    "speech_builtin_voice_approvals": frozenset(
        {
            "voice_id",
            "revision",
            "revision_id",
            "binding_revision_id",
            "approval_id",
            "source_approval_id",
            "facts",
            "expires_at",
        }
    ),
    "speech_builtin_voice_source_approvals": frozenset(
        {
            "source_approval_id",
            "source_revision",
            "source_digest",
            "native_speaker_id",
            "expires_at",
        }
    ),
    "speech_builtin_voice_source_revocations": frozenset({"source_approval_id"}),
    "speech_builtin_voice_revocations": frozenset({"approval_id"}),
    "speech_builtin_voice_qualification_provenance": frozenset(
        {"voice_id", "revision", "source_kind", "probe_authorization_id", "attestation_id"}
    ),
    "speech_builtin_voice_operator_attestations": frozenset(
        {"attestation_id", "observed_at_us", "expires_at_us"}
    ),
}


def require_builtin_voice(
    cursor: PublicationCursor,
    *,
    voice_id: str,
    revision: int,
    revision_id: str,
    binding_revision_id: str,
    instance_id: str,
    instance_generation: int,
    host_node_id: str,
    gateway_id: str,
    policy_revision_id: str,
    command: dict[str, Any] | None = None,
    sample_rate_hz: int | None = None,
    gateway_policy_digest: str | None = None,
    native_speaker_id: str | None = None,
) -> dict[str, Any]:
    try:
        observed_us = now_us(cast(ClockReader, cursor))
    except (LookupError, TypeError) as error:
        raise AdmissionRejectedError("policy_or_resource_disabled") from error
    observed_at = datetime.fromtimestamp(observed_us / 1_000_000, tz=UTC)
    cursor.execute(
        # 微秒在应用侧换算:方言没有 `extract(epoch ...)`。
        "SELECT a.facts, a.expires_at AS expires_at, "
        "? AS now_us, "
        f"({qualification_source_state_sql('q')}) AS source_state "
        "FROM speech_builtin_voice_qualifications q "
        "JOIN speech_builtin_voice_approvals a ON a.approval_id=q.approval_id "
        "AND a.voice_id=q.voice_id AND a.revision=q.revision "
        "AND a.revision_id=q.revision_id AND a.binding_revision_id=q.binding_revision_id "
        "JOIN speech_builtin_voice_source_approvals s ON s.source_approval_id=a.source_approval_id "
        "WHERE q.voice_id=? AND q.revision=? AND q.revision_id=? "
        "AND q.binding_revision_id=? AND a.expires_at > ? "
        "AND q.document=a.facts->'public_document' "
        "AND q.document->>'voice_id'=q.voice_id AND q.document->>'revision'=q.revision "
        "AND a.facts->>'source_approval_id'=s.source_approval_id "
        "AND a.facts->>'binding_revision_id'=q.binding_revision_id "
        "AND q.native_speaker_id=a.facts->>'native_speaker_id' "
        "AND s.source_revision=a.facts->>'source_revision' "
        "AND s.source_digest=a.facts->>'source_digest' "
        "AND s.native_speaker_id=a.facts->>'native_speaker_id' "
        "AND a.facts->>'instance_id'=? AND a.facts->>'generation'=? "
        "AND a.facts->>'host_node_id'=? AND a.facts->>'gateway_id'=? "
        "AND a.facts->>'gateway_policy_revision_id'=? "
        "AND s.expires_at > ? "
        "AND NOT EXISTS (SELECT 1 FROM speech_builtin_voice_source_revocations sr "
        "WHERE sr.source_approval_id=s.source_approval_id) "
        "AND NOT EXISTS (SELECT 1 FROM speech_builtin_voice_revocations r "
        "WHERE r.approval_id=a.approval_id) "
        "AND EXISTS (SELECT 1 FROM speech_publications p "
        "WHERE p.kind='voice' AND p.object_id=q.voice_id AND p.revision=q.revision "
        "AND p.revision_id=q.revision_id) "
        "AND NOT EXISTS (SELECT 1 FROM speech_publication_retirements r "
        "WHERE r.kind='voice' AND r.object_id=q.voice_id AND r.revision=q.revision "
        "AND r.revision_id=q.revision_id)",
        (
            # 同一个瞬间:批准/来源的有效期判定与回给调用方的时间点共用一次读取.
            observed_us,
            voice_id,
            str(revision),
            revision_id,
            binding_revision_id,
            observed_at,
            instance_id,
            str(instance_generation),
            host_node_id,
            gateway_id,
            policy_revision_id,
            # 第二个到期判定:来源批准在同一瞬间仍然有效.
            observed_at,
        ),
    )
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise AdmissionRejectedError("policy_or_resource_disabled")
    state = rows[0].get("source_state")
    if state != STATE_EVIDENCED:
        # The row is published, unexpired and matches this request, but nothing
        # evidences where its qualification came from: name that instead of
        # answering the generic refusal an operator would read as "nothing here".
        # The log line keeps the code and the state: "revoked qualification" and "no
        # evidence for this qualification" reach the sync TTS surface as the same
        # 404, and only the log can tell an operator which one happened.
        _LOGGER.warning(
            "builtin voice qualification refused: voice=%s revision=%s code=%s state=%s",
            voice_id,
            revision,
            SOURCE_UNVERIFIED,
            state,
        )
        raise AdmissionRejectedError(SOURCE_UNVERIFIED, source_refusal_detail(cast(str, state)))
    facts = rows[0]["facts"]
    try:
        BuiltinVoiceFacts(facts)
        validate_response("getVoiceRevision", 200, {"body": facts["public_document"]})
        if (
            facts["expires_at_us"] != to_epoch_us(rows[0]["expires_at"])
            or facts["checked_at_us"] > rows[0]["now_us"]
        ):
            raise ValueError("invalid qualification time")
        if (facts["verifier_id"], facts["verifier_version"]) == MANAGED_PCM_VERIFIER:
            cursor.execute(
                "SELECT 1 FROM speech_builtin_voice_qualification_provenance "
                "WHERE voice_id=? AND revision=? AND source_kind='controller_observed' "
                "AND probe_authorization_id=? AND attestation_id IS NULL",
                (voice_id, str(revision), managed_pcm_probe_authorization_id(facts)),
            )
            if len(cursor.fetchall()) != 1:
                raise ValueError("managed PCM source differs from its original probe")
        if gateway_policy_digest is not None and (
            facts.get("gateway_policy_digest") != gateway_policy_digest
            or facts.get("native_speaker_id") != native_speaker_id
        ):
            raise ValueError("qualification authority mismatch")
        if command is not None:
            require_qualified_parameters(facts, command, sample_rate_hz)
    except ValueError, TypeError, KeyError, ContractValidationError:
        raise AdmissionRejectedError("policy_or_resource_disabled") from None
    return cast(dict[str, Any], facts)


def managed_pcm_probe_authorization_id(facts: dict[str, Any]) -> str:
    """Name the full PCM observation's original authorization for provenance."""
    identifier = facts["managed_realtime_pcm"]["observations"]["full_pcm"]["authorization_id"]
    if not isinstance(identifier, str) or not identifier:
        raise ValueError("managed PCM authorization is missing")
    return identifier


def require_qualified_parameters(
    facts: dict[str, Any], command: dict[str, Any], sample_rate_hz: int | None
) -> None:
    """Reject any effective request not covered by the immutable qualification."""
    try:
        caps = facts["qualified_capabilities"]
        parameters = command["parameters"]
        text = command["text"]
        if (
            not isinstance(caps, dict)
            or not isinstance(parameters, dict)
            or not isinstance(text, str)
            or type(sample_rate_hz) is not int
            or parameters.get("text_commit_mode") != "explicit"
            or parameters.get("audio_delivery") != "complete"
            or (parameters["instructions"] and caps.get("supports_instructions") is not True)
            or (parameters["speed"] != 1 and caps.get("supports_speed") is not True)
            or (parameters["seed"] is not None and caps.get("supports_seed") is not True)
        ):
            raise ValueError
        _require_capability_envelope(
            facts,
            language=parameters["language"],
            audio_format=parameters["response_format"],
            sample_rate_hz=sample_rate_hz,
            mode=parameters["audio_delivery"],
            codepoints=len(text),
        )
        if parameters["speed"] != 1:
            speed_range = caps.get("speed_range")
            if (
                not isinstance(speed_range, dict)
                or type(speed_range.get("minimum")) not in (int, float)
                or type(speed_range.get("maximum")) not in (int, float)
                or not speed_range["minimum"] <= parameters["speed"] <= speed_range["maximum"]
            ):
                raise ValueError
    except ValueError, TypeError, KeyError:
        raise AdmissionRejectedError("policy_or_resource_disabled") from None


def require_realtime_builtin_capabilities(
    cursor: PublicationCursor,
    facts: dict[str, Any],
    *,
    voice_revision_id: str,
    language: str | None = None,
    codepoints: int = 1,
) -> None:
    """Require the published PCM/chunked envelope and its matching qualification."""
    try:
        _require_capability_envelope(
            facts,
            language=language,
            audio_format="pcm",
            sample_rate_hz=24_000,
            mode="chunked",
            codepoints=codepoints,
        )
        if (facts["verifier_id"], facts["verifier_version"]) == MANAGED_PCM_VERIFIER:
            require_managed_pcm_qualification(cursor, facts, voice_revision_id=voice_revision_id)
        elif facts["attestation"]["kind"] != "operator_attested":
            raise ValueError
    except ValueError, TypeError, KeyError:
        raise AdmissionRejectedError("policy_or_resource_disabled") from None


def _require_capability_envelope(
    facts: dict[str, Any],
    *,
    language: str | None,
    audio_format: str,
    sample_rate_hz: int,
    mode: str,
    codepoints: int,
) -> None:
    for allowed in (facts["qualified_capabilities"], facts["public_document"]["capabilities"]):
        if (
            not isinstance(allowed, dict)
            or any(
                type(allowed.get(key)) is not list
                for key in ("languages", "audio_formats", "sample_rates_hz", "modes")
            )
            or type(allowed.get("max_input_codepoints")) is not int
            or not 0 <= codepoints <= allowed["max_input_codepoints"]
            or (language is not None and language not in allowed["languages"])
            or audio_format not in allowed["audio_formats"]
            or sample_rate_hz not in allowed["sample_rates_hz"]
            or mode not in allowed["modes"]
        ):
            raise ValueError
