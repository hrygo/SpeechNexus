"""Transactional promotion of an independently approved builtin voice."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from speechnexus_contracts.voice_catalogue_http import validate_response

from speechnexus_backend.speech.domain.admission import AdmissionRejectedError
from speechnexus_backend.speech.domain.builtin_voice_qualification import (
    MANAGED_PCM_VERIFIER,
    BuiltinVoiceFacts,
)
from speechnexus_backend.speech.domain.owners import REALTIME_TTS_POOL
from speechnexus_backend.speech.domain.publications import Publication
from speechnexus_backend.speech.infrastructure.binding_disable_barrier import lock_binding
from speechnexus_backend.speech.infrastructure.binding_publication_evidence_sql import (
    find_binding_revision_document,
    find_evidence,
)
from speechnexus_backend.speech.infrastructure.builtin_voice_qualification import (
    managed_pcm_probe_authorization_id,
    require_realtime_builtin_capabilities,
)
from speechnexus_backend.speech.infrastructure.catalog_keyed_lock import lock_voice
from speechnexus_backend.speech.infrastructure.publications_postgres import PostgresPublications
from speechnexus_backend.speech.infrastructure.publications_sql import (
    PublicationCursor,
    append_publication,
    find_publication,
)
from speechnexus_backend.speech.interfaces.binding_release_evidence import (
    verify_binding_release_evidence,
)
from speechnexus_portable_sql.clock import ClockReader, now_us


class BuiltinVoicePublicationRejectedError(Exception):
    """Missing approval, stale target, or conflicting original intent."""


def publish_builtin_voice(
    store: PostgresPublications,
    *,
    key_digest: str,
    approval_id: str,
    database: str,
    schema: str,
    installation_id: str,
    expected_head: str | None,
    artifact_pin: bytes,
    manifest: bytes,
    report: bytes,
    scenario_evidence: bytes,
) -> dict[str, Any]:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", key_digest):
        raise ValueError("invalid intent digest")
    request = {
        "approval_id": approval_id,
        "database": database,
        "schema": schema,
        "installation_id": installation_id,
        "expected_head": expected_head,
        "artifact_pin_digest": "sha256:" + hashlib.sha256(artifact_pin).hexdigest(),
        "manifest_digest": "sha256:" + hashlib.sha256(manifest).hexdigest(),
        "report_digest": "sha256:" + hashlib.sha256(report).hexdigest(),
        "scenario_evidence_digest": "sha256:" + hashlib.sha256(scenario_evidence).hexdigest(),
    }

    def operation(cursor: Any) -> dict[str, Any]:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended("
            "'speechnexus:builtin-voice-intent:' || current_schema() || ':' || ?, 0))",
            (key_digest,),
        )
        cursor.execute(
            "SELECT intent FROM speech_builtin_voice_publish_intents WHERE key_digest=?",
            (key_digest,),
        )
        existing = cursor.fetchall()
        if existing:
            saved = existing[0]["intent"]
            if saved["request"] != request:
                raise BuiltinVoicePublicationRejectedError("idempotency_conflict")
            return {
                "status": "replay",
                "voice_id": saved["voice_id"],
                "revision": saved["revision"],
            }
        cursor.execute(
            "SELECT current_database() AS db, current_schema() AS schema, "
            "CAST(installation_id AS text) AS installation_id FROM speech_publication_installation "
            "WHERE singleton IS TRUE"
        )
        targets = cursor.fetchall()
        if len(targets) != 1 or (
            targets[0]["db"],
            targets[0]["schema"],
            targets[0]["installation_id"],
        ) != (database, schema, installation_id):
            raise BuiltinVoicePublicationRejectedError("target_changed")
        observed_at = _portable_now_at(cursor)
        cursor.execute(
            "SELECT a.*, s.source_revision, s.source_digest, s.native_speaker_id AS source_speaker "
            "FROM speech_builtin_voice_approvals a JOIN speech_builtin_voice_source_approvals s "
            "ON s.source_approval_id=a.source_approval_id WHERE a.approval_id=? "
            "AND a.expires_at > ? AND s.expires_at > ? "
            "AND NOT EXISTS (SELECT 1 FROM speech_builtin_voice_revocations r "
            "WHERE r.approval_id=a.approval_id) "
            "AND NOT EXISTS (SELECT 1 FROM speech_builtin_voice_source_revocations r "
            "WHERE r.source_approval_id=s.source_approval_id)",
            (approval_id, observed_at, observed_at),
        )
        rows = cursor.fetchall()
        if len(rows) != 1:
            raise BuiltinVoicePublicationRejectedError("not_qualified")
        a = rows[0]
        f = a["facts"]
        BuiltinVoiceFacts(f)
        validate_response("getVoiceRevision", 200, {"body": f["public_document"]})
        d = f["public_document"]
        if (
            (
                f["source_approval_id"],
                f["source_revision"],
                f["source_digest"],
                f["native_speaker_id"],
            )
            != (
                a["source_approval_id"],
                a["source_revision"],
                a["source_digest"],
                a["source_speaker"],
            )
            or f["binding_revision_id"] != a["binding_revision_id"]
            or (d["voice_id"], d["revision"]) != (a["voice_id"], a["revision"])
        ):
            raise BuiltinVoicePublicationRejectedError("evidence_mismatch")
        # Match the actual independently stored approval expiry, not caller JSON.
        expiry_delta = a["expires_at"] - datetime(1970, 1, 1, tzinfo=UTC)
        expiry_us = (
            expiry_delta.days * 86400 + expiry_delta.seconds
        ) * 1_000_000 + expiry_delta.microseconds
        if expiry_us != f["expires_at_us"]:
            raise BuiltinVoicePublicationRejectedError("expiry_mismatch")
        lock_binding(cursor, f["binding_id"])
        lock_voice(cursor, a["voice_id"])
        now_us = _portable_now_us(cursor)
        if f["checked_at_us"] > now_us:
            raise BuiltinVoicePublicationRejectedError("qualification_from_future")
        source = _recorded_source(cursor, approval_id, a, f, now_us)
        cursor.execute(
            "SELECT 1 FROM speech_publication_heads WHERE kind='binding' "
            "AND object_id=? AND revision=? AND revision_id=?",
            (f["binding_id"], f["binding_revision"], f["binding_revision_id"]),
        )
        if len(cursor.fetchall()) != 1:
            raise BuiltinVoicePublicationRejectedError("binding_changed")
        binding = find_publication(cursor, "binding", f["binding_id"], int(f["binding_revision"]))
        evidence = find_evidence(cursor, f["binding_id"], int(f["binding_revision"]))
        definition = find_binding_revision_document(
            cursor, f["binding_id"], int(f["binding_revision"])
        )
        if (
            binding is None
            or evidence is None
            or definition is None
            or definition[0] != f["binding_revision_id"]
        ):
            raise BuiltinVoicePublicationRejectedError("binding_evidence_missing")
        domains = json.loads(definition[1])["parameter_domains"]["tts"]
        caps, qualified = d["capabilities"], f["qualified_capabilities"]
        for public_key, domain_key in (
            ("languages", "languages"),
            ("audio_formats", "audio_formats"),
            ("sample_rates_hz", "sample_rates_hz"),
            ("modes", "audio_delivery_modes"),
        ):
            if not set(caps[public_key]) <= set(domains[domain_key]) or not set(
                caps[public_key]
            ) <= set(qualified[public_key]):
                raise BuiltinVoicePublicationRejectedError("capabilities_mismatch")
        limit = caps.get("max_input_codepoints")
        if (
            type(limit) is not int
            or limit > domains["max_input_codepoints"]
            or limit > qualified["max_input_codepoints"]
        ):
            raise BuiltinVoicePublicationRejectedError("capabilities_mismatch")
        verified = verify_binding_release_evidence(
            publication=binding,
            recorded_evidence=evidence,
            binding_definition=definition[1].encode("utf-8"),
            artifact_pin=artifact_pin,
            manifest=manifest,
            report=report,
            scenario_evidence=scenario_evidence,
            now=datetime.now(UTC),
        )
        if verified.expires_at is None or a["expires_at"] > verified.expires_at:
            raise BuiltinVoicePublicationRejectedError("binding_evidence_expired")
        model = json.loads(artifact_pin)["model"]
        manifest_document = json.loads(manifest)
        if model["repository"] != f["model_id"] or model["revision"] != f["model_revision"]:
            raise BuiltinVoicePublicationRejectedError("binding_evidence_mismatch")
        if (
            "chunked" in caps["modes"]
            or (f["verifier_id"], f["verifier_version"]) == MANAGED_PCM_VERIFIER
        ):
            _require_realtime_manifest(
                cursor, manifest_document, f, voice_revision_id=a["revision_id"]
            )
        elif "tts_file" not in manifest_document["supported_tasks"]:
            raise BuiltinVoicePublicationRejectedError("binding_evidence_mismatch")
        if (
            verified.manifest_id,
            verified.report_id,
            verified.manifest_digest,
            verified.report_digest,
        ) != (
            f["capacity_manifest_id"],
            f["qualification_report_id"],
            f["capacity_manifest_digest"],
            f["qualification_report_digest"],
        ) or not any(
            pin.model_digest == f["model_artifact_digest"] and pin.image_digest == f["image_digest"]
            for pin in verified.stage_pins
        ):
            raise BuiltinVoicePublicationRejectedError("binding_evidence_mismatch")
        # Recheck revocations after acquiring the same voice lock as revocation writers.
        observed_at = _portable_now_at(cursor)
        cursor.execute(
            "SELECT 1 FROM speech_builtin_voice_approvals a "
            "JOIN speech_builtin_voice_source_approvals s "
            "ON s.source_approval_id=a.source_approval_id WHERE a.approval_id=? "
            "AND a.expires_at > ? AND s.expires_at > ? "
            "AND NOT EXISTS (SELECT 1 FROM speech_builtin_voice_revocations r "
            "WHERE r.approval_id=a.approval_id) "
            "AND NOT EXISTS (SELECT 1 FROM speech_builtin_voice_source_revocations r "
            "WHERE r.source_approval_id=s.source_approval_id)",
            (approval_id, observed_at, observed_at),
        )
        if len(cursor.fetchall()) != 1:
            raise BuiltinVoicePublicationRejectedError("not_qualified")
        cursor.execute(
            "SELECT revision FROM speech_publication_heads WHERE kind='voice' AND object_id=?",
            (a["voice_id"],),
        )
        heads = cursor.fetchall()
        if (heads[0]["revision"] if heads else None) != expected_head or find_publication(
            cursor, "voice", a["voice_id"], int(a["revision"])
        ) is not None:
            raise BuiltinVoicePublicationRejectedError("publication_conflict")
        published_at = datetime.fromisoformat(d["published_at"].replace("Z", "+00:00"))
        if published_at.tzinfo is None:
            raise BuiltinVoicePublicationRejectedError("invalid_publication_time")
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        delta = published_at.astimezone(UTC) - epoch
        published_at_us = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
        pub = Publication(
            "voice", a["voice_id"], int(a["revision"]), a["revision_id"], published_at_us
        )
        if not append_publication(cursor, pub):
            raise BuiltinVoicePublicationRejectedError("publication_conflict")
        cursor.execute(
            "INSERT INTO speech_builtin_voice_qualifications "
            "(voice_id, revision, revision_id, binding_revision_id, approval_id, document, "
            "native_speaker_id) VALUES (?,?,?,?,?,CAST(? AS jsonb),?)",
            (
                a["voice_id"],
                a["revision"],
                a["revision_id"],
                a["binding_revision_id"],
                approval_id,
                json.dumps(d),
                f["native_speaker_id"],
            ),
        )
        saved = {
            "request": request,
            "voice_id": a["voice_id"],
            "revision": a["revision"],
            "revision_id": a["revision_id"],
            "facts": f,
        }
        cursor.execute(
            "INSERT INTO speech_builtin_voice_qualification_provenance "
            "(voice_id,revision,source_kind,evidence_kind,attestation_id,"
            "probe_authorization_id) VALUES (?,?,?,?,?,?)",
            (
                a["voice_id"],
                a["revision"],
                source.source_kind,
                source.evidence_kind,
                source.attestation_id,
                source.probe_authorization_id,
            ),
        )
        cursor.execute(
            "INSERT INTO speech_builtin_voice_publish_intents "
            "(key_digest,intent,voice_id,revision) VALUES (?,CAST(? AS jsonb),?,?)",
            (key_digest, json.dumps(saved), a["voice_id"], a["revision"]),
        )
        return {"status": "created", "voice_id": a["voice_id"], "revision": a["revision"]}

    return store._run(operation, preserve=(BuiltinVoicePublicationRejectedError,))


@dataclass(frozen=True, slots=True)
class RecordedSource:
    """The producer an approval is evidenced by, plus the row that proves it."""

    source_kind: str
    evidence_kind: str
    attestation_id: str | None
    probe_authorization_id: str | None


def _require_realtime_manifest(
    cursor: PublicationCursor,
    manifest: dict[str, Any],
    facts: dict[str, Any],
    *,
    voice_revision_id: str,
) -> None:
    try:
        require_realtime_builtin_capabilities(cursor, facts, voice_revision_id=voice_revision_id)
    except AdmissionRejectedError:
        raise BuiltinVoicePublicationRejectedError("capabilities_mismatch") from None
    stages = manifest["stage_graph"]
    if (
        "tts_realtime" not in manifest["supported_tasks"]
        or manifest["pool_id"] != REALTIME_TTS_POOL
        or manifest["service_class"] != "realtime"
        or manifest["loading_policy"] != "resident"
        or "pcm_s16le_24k_mono" not in manifest["supported_output_formats"]
        or len(stages) != 1
        or stages[0]["stage_role"] != "tts_talker"
        or stages[0]["emits_audio_pcm"] is not True
    ):
        raise BuiltinVoicePublicationRejectedError("binding_evidence_mismatch")


def _recorded_source(
    cursor: Any, approval_id: str, approval: dict[str, Any], facts: dict[str, Any], now_us: int
) -> RecordedSource:
    """Classify an approval by evidence, never by the absence of a row.

    A ``controller_observed`` label requires the probe authorization the approval
    names: the attestation identity holds column-level INSERT on this ledger but no
    right to ``probe_authorization_id``, so a row it forges cannot carry one and can
    never be read as an observation. An operator-attested approval must have its
    attestation record agree with the approval it names and must not name a probe
    authorization. Anything else is recorded as ``unverified`` -- a third, explicit
    label rather than a silent attribution to the controller.
    """
    probe = approval["probe_authorization_id"]
    operator = facts.get("verifier_id") == "operator-attested-customvoice-v1"
    cursor.execute(
        "SELECT attestation_id,approval_id,voice_id,revision,revision_id,binding_revision_id,"
        "source_approval_id,instance_id,instance_generation,fencing_token,image_digest,"
        "template_digest,declared_lifecycle_digest,model_artifact_digest,observed_at_us,"
        "expires_at_us,declaration_digest "
        "FROM speech_builtin_voice_operator_attestations WHERE approval_id=?",
        (approval_id,),
    )
    rows = cursor.fetchall()
    if not operator:
        # A probe-shaped approval must not own an attestation record: the two
        # producers write disjoint approvals, so a row here means the ledger was
        # tampered with and the provenance write must not proceed.
        if rows:
            raise BuiltinVoicePublicationRejectedError("attestation_mismatch")
        if (facts.get("verifier_id"), facts.get("verifier_version")) == MANAGED_PCM_VERIFIER:
            try:
                if probe != managed_pcm_probe_authorization_id(facts):
                    raise ValueError
            except ValueError, TypeError, KeyError:
                raise BuiltinVoicePublicationRejectedError("evidence_mismatch") from None
        if probe is None:
            return RecordedSource("unverified", "absent", None, None)
        return RecordedSource("controller_observed", "probe_authorization", None, probe)
    if len(rows) != 1:
        raise BuiltinVoicePublicationRejectedError("attestation_missing")
    attestation = rows[0]
    recorded = facts.get("attestation")
    if (
        facts.get("verifier_id") != "operator-attested-customvoice-v1"
        or not isinstance(recorded, dict)
        or attestation["attestation_id"] != recorded.get("attestation_id")
        or attestation["approval_id"] != approval_id
        or attestation["voice_id"] != approval["voice_id"]
        or attestation["revision"] != approval["revision"]
        or attestation["revision_id"] != approval["revision_id"]
        or attestation["binding_revision_id"] != approval["binding_revision_id"]
        or attestation["source_approval_id"] != approval["source_approval_id"]
        or attestation["instance_id"] != facts.get("instance_id")
        or str(attestation["instance_generation"]) != facts.get("generation")
        or attestation["image_digest"] != facts.get("image_digest")
        or attestation["model_artifact_digest"] != facts.get("model_artifact_digest")
        or attestation["declaration_digest"] != facts.get("declaration_digest")
        or probe is not None
        or attestation["observed_at_us"] != facts.get("checked_at_us")
        or attestation["expires_at_us"] != facts.get("expires_at_us")
        or not attestation["observed_at_us"] <= now_us < attestation["expires_at_us"]
    ):
        raise BuiltinVoicePublicationRejectedError("attestation_mismatch")
    return RecordedSource(
        "operator_attested", "operator_attestation", cast(str, attestation["attestation_id"]), None
    )


def _portable_now_us(cursor: Any) -> int:
    """「现在」只从便携时钟读一次;失败按本模块的错误语义上报."""

    try:
        return now_us(cast(ClockReader, cursor))
    except (LookupError, TypeError) as error:
        raise BuiltinVoicePublicationRejectedError("clock_unavailable") from error


def _portable_now_at(cursor: Any) -> datetime:
    """把一个时间点交给语句做到期判定;与 `_portable_now_us` 同一读取点."""

    return datetime.fromtimestamp(_portable_now_us(cursor) / 1_000_000, tz=UTC)
