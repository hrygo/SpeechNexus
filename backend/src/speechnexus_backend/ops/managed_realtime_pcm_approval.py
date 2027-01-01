"""Approve a builtin voice from two independently recorded managed PCM observations."""

import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from speechnexus_contracts.voice_catalogue_http import validate_response

from speechnexus_backend.ops.builtin_voice_publication import (
    BuiltinVoicePublicationRejectedError,
    _require_realtime_manifest,
)
from speechnexus_backend.ops.realtime_pcm_observation import _read_observation
from speechnexus_backend.ops.realtime_qualification_probe import RealtimeQualificationProbe
from speechnexus_backend.speech.domain.builtin_voice_qualification import (
    MANAGED_PCM_REQUIRED_CHECKS,
    MANAGED_PCM_VERIFIER,
    BuiltinVoiceFacts,
    managed_pcm_capabilities,
)
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.runtime_intents import identifier
from speechnexus_backend.speech.infrastructure.admission_recovery_sql import AdmissionCursor
from speechnexus_backend.speech.infrastructure.binding_disable_barrier import (
    lock_binding,
    revision_is_disabled,
)
from speechnexus_backend.speech.infrastructure.binding_publication_evidence_sql import (
    find_binding_revision_document,
    find_evidence,
)
from speechnexus_backend.speech.infrastructure.catalog_keyed_lock import lock_voice
from speechnexus_backend.speech.infrastructure.managed_realtime_pcm_evidence import (
    _QUALIFICATION_PINS,
    ManagedPcmObservationPair,
    read_managed_pcm_pair,
)
from speechnexus_backend.speech.infrastructure.publications_postgres import PostgresPublications
from speechnexus_backend.speech.infrastructure.publications_sql import find_publication
from speechnexus_backend.speech.infrastructure.qualification_readiness import (
    require_qualification_readiness,
)
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    ApprovedRealtimeRecipe,
)
from speechnexus_backend.speech.infrastructure.realtime_pcm_observation_schema import (
    PCM_OBSERVATIONS,
)
from speechnexus_backend.speech.interfaces.binding_release_evidence import (
    MAX_DOCUMENT_BYTES,
    verify_binding_release_evidence,
)
from speechnexus_portable_sql.clock import ClockReader, now_us, to_epoch_us
from speechnexus_portable_sql.transaction import insert_if_absent
from speechnexus_portable_sql.vendor import Jsonb

_UNVERIFIED = "managed_realtime_pcm_approval_unverified"
_CONFLICT = "managed_realtime_pcm_approval_conflict"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class ManagedRealtimePcmApprovalError(ValueError):
    """The exact authorized pair cannot support this approval."""


def _replay(
    cursor: AdmissionCursor,
    approval_id: str,
    full: RealtimeQualificationProbe,
    cancel: RealtimeQualificationProbe,
    request: dict[str, Any],
) -> bool:
    cursor.execute(
        "SELECT voice_id,revision,revision_id,binding_revision_id,source_approval_id,"
        "facts,expires_at,probe_authorization_id,result_intent "
        "FROM speech_builtin_voice_approvals WHERE approval_id=?",
        (approval_id,),
    )
    rows = cursor.fetchall()
    if not rows:
        return False
    auth = full._auth
    try:
        (row,) = rows
        facts = row["facts"]
        BuiltinVoiceFacts(facts)
        references = facts["managed_realtime_pcm"]
        if (
            (
                row["voice_id"],
                row["revision"],
                row["revision_id"],
                row["binding_revision_id"],
                row["source_approval_id"],
                row["probe_authorization_id"],
            )
            != (
                auth["voice_id"],
                auth["voice_revision"],
                auth["voice_revision_id"],
                auth["binding_revision_id"],
                auth["source_approval_id"],
                full.authorization_id,
            )
            or references["observations"]["full_pcm"]["authorization_id"] != full.authorization_id
            or references["observations"]["cancel_after_first_pcm"]["authorization_id"]
            != cancel.authorization_id
            or to_epoch_us(row["expires_at"]) != facts["expires_at_us"]
            or row["result_intent"]
            != _result_intent(request, references, facts["probe_evidence_digest"])
        ):
            raise ValueError
    except KeyError, TypeError, ValueError, OverflowError:
        raise ManagedRealtimePcmApprovalError(_CONFLICT) from None
    return True


def _result_intent(
    request: dict[str, Any], references: dict[str, Any], evidence_digest: str
) -> dict[str, Any]:
    return request | {"managed_realtime_pcm": references, "probe_evidence_digest": evidence_digest}


def _observe_pair(
    cursor: AdmissionCursor, full: RealtimeQualificationProbe, cancel: RealtimeQualificationProbe
) -> ManagedPcmObservationPair:
    pair = read_managed_pcm_pair(cursor, full.authorization_id, cancel.authorization_id)
    if pair.full_authorization != full._auth or pair.cancel_authorization != cancel._auth:
        raise ManagedRealtimePcmApprovalError(_UNVERIFIED)
    for probe in (full, cancel):
        observed = _read_observation(cursor, probe)
        recorded = pair.references["observations"][probe.mode]
        if observed is None or canonical_digest(asdict(observed)) != recorded["evidence_digest"]:
            raise ManagedRealtimePcmApprovalError(_UNVERIFIED)
    return pair


def _approval_facts(
    auth: dict[str, Any],
    pair: ManagedPcmObservationPair,
    source: dict[str, Any],
    model: dict[str, Any],
    revision: int,
    binding_codepoint_limit: int,
    checked_us: int,
    expiry: datetime,
) -> dict[str, Any]:
    caps = managed_pcm_capabilities()
    checked_at = (_EPOCH + timedelta(microseconds=checked_us)).isoformat().replace("+00:00", "Z")
    document = {
        "resource_type": "voice_revision",
        "voice_id": auth["voice_id"],
        "revision": auth["voice_revision"],
        "object": "nexus.voice_revision",
        "display_name": auth["native_speaker_id"],
        "capabilities": {
            **caps,
            "max_input_codepoints": min(caps["max_input_codepoints"], binding_codepoint_limit),
        },
        "validation": {
            "validation_id": auth["report_id"],
            "status": "passed",
            "checked_at": checked_at,
        },
        "published_at": checked_at,
        "retired_at": None,
        "disabled_reason": None,
        "source": {
            "type": "builtin",
            "draft_id": None,
            "draft_revision": None,
            "source_asset_digest": None,
        },
        "status": "published",
        "model_binding": {"id": auth["binding_id"], "revision": str(revision)},
    }
    verifier_id, verifier_version = MANAGED_PCM_VERIFIER
    return {
        **{key: auth[pin] for key, pin in _QUALIFICATION_PINS.items()},
        "source_revision": source["source_revision"],
        "source_digest": source["source_digest"],
        "probe_evidence_digest": pair.evidence_digest,
        "managed_realtime_pcm": pair.references,
        "verifier_id": verifier_id,
        "verifier_version": verifier_version,
        "required_checks": sorted(MANAGED_PCM_REQUIRED_CHECKS),
        "model_id": model["repository"],
        "model_revision": model["revision"],
        "generation": str(auth["instance_generation"]),
        "binding_revision": str(revision),
        "checked_at_us": checked_us,
        "expires_at_us": to_epoch_us(expiry),
        "public_document": document,
        "qualified_capabilities": caps,
    }


def approve_managed_realtime_pcm(
    store: PostgresPublications,
    *,
    approval_id: str,
    full_authorization: dict[str, Any],
    cancel_authorization: dict[str, Any],
    recipe: ApprovedRealtimeRecipe,
    artifact_pin: bytes,
    manifest: bytes,
    report: bytes,
    scenario_evidence: bytes,
) -> str:
    """Persist only an exact, previously observed full and cancelled probe pair."""
    originals = {
        "artifact_pin": artifact_pin,
        "manifest": manifest,
        "report": report,
        "scenario_evidence": scenario_evidence,
    }
    try:
        identifier(approval_id)
        full = RealtimeQualificationProbe(full_authorization, recipe)
        cancel = RealtimeQualificationProbe(cancel_authorization, recipe)
        if (
            full.mode != "full_pcm"
            or cancel.mode != "cancel_after_first_pcm"
            or full.authorization_id == cancel.authorization_id
            or any(not 1 <= len(raw) <= MAX_DOCUMENT_BYTES for raw in originals.values())
        ):
            raise ValueError
        request = {
            "purpose": "managed_realtime_pcm_approval",
            "approval_id": approval_id,
            "recipe_digest": recipe.approved.recipe_digest,
            "full_authorization_id": full.authorization_id,
            "full_authorization_digest": canonical_digest(full._auth),
            "cancel_authorization_id": cancel.authorization_id,
            "cancel_authorization_digest": canonical_digest(cancel._auth),
            **{
                name + "_digest": "sha256:" + hashlib.sha256(raw).hexdigest()
                for name, raw in originals.items()
            },
        }
    except KeyError, TypeError, ValueError, OverflowError, RecursionError:
        raise ManagedRealtimePcmApprovalError(_UNVERIFIED) from None

    def operation(cursor: AdmissionCursor) -> str:
        cursor.execute(
            "SELECT NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles r "
            "WHERE pg_catalog.pg_has_role(SESSION_USER,r.oid,'MEMBER') AND ("
            "pg_catalog.has_any_column_privilege(r.oid,?, 'INSERT, UPDATE') "
            "OR pg_catalog.has_table_privilege(r.oid,?, 'DELETE, TRUNCATE, TRIGGER'))) "
            "AS independent",
            (PCM_OBSERVATIONS, PCM_OBSERVATIONS),
        )
        if cursor.fetchall() != [{"independent": True}]:
            raise ManagedRealtimePcmApprovalError("managed_realtime_pcm_approval_writer_forbidden")
        auth = full._auth
        lock_binding(cursor, auth["binding_id"])
        lock_voice(cursor, auth["voice_id"])
        replayed = _replay(cursor, approval_id, full, cancel, request)
        try:
            full._require_approved(cursor)
            cancel._require_approved(cursor)
            if replayed:
                return "replayed"
            pair = _observe_pair(cursor, full, cancel)
            if revision_is_disabled(cursor, auth["binding_id"], auth["binding_revision_id"]):
                raise ValueError
            cursor.execute(
                "SELECT revision FROM speech_binding_revisions "
                "WHERE binding_id=? AND revision_id=?",
                (auth["binding_id"], auth["binding_revision_id"]),
            )
            (row,) = cursor.fetchall()
            revision = int(row["revision"])
            publication = find_publication(cursor, "binding", auth["binding_id"], revision)
            evidence = find_evidence(cursor, auth["binding_id"], revision)
            definition = find_binding_revision_document(cursor, auth["binding_id"], revision)
            if publication is None or evidence is None or definition is None:
                raise ValueError
            clock = cast(ClockReader, cursor)
            release = verify_binding_release_evidence(
                publication=publication,
                recorded_evidence=evidence,
                binding_definition=definition[1].encode(),
                artifact_pin=artifact_pin,
                manifest=manifest,
                report=report,
                scenario_evidence=scenario_evidence,
                now=_EPOCH + timedelta(microseconds=now_us(clock)),
            )
            if release != recipe.release or release.expires_at is None:
                raise ValueError
            require_qualification_readiness(
                cursor, auth, clock=lambda: now_us(clock), fencing_token=auth["fencing_token"]
            )
            checked_us = now_us(clock)
            checked_at = _EPOCH + timedelta(microseconds=checked_us)
            cursor.execute(
                "SELECT s.source_revision,s.source_digest,s.expires_at "
                "FROM speech_builtin_voice_source_approvals s "
                "WHERE s.source_approval_id=? AND s.voice_id=? AND s.native_speaker_id=? "
                "AND s.expires_at > ? AND NOT EXISTS "
                "(SELECT 1 FROM speech_builtin_voice_source_revocations r "
                "WHERE r.source_approval_id=s.source_approval_id)",
                (
                    auth["source_approval_id"],
                    auth["voice_id"],
                    auth["native_speaker_id"],
                    checked_at,
                ),
            )
            (source,) = cursor.fetchall()
            expiry = min(source["expires_at"], release.expires_at, checked_at + timedelta(days=1))
            if expiry <= checked_at:
                raise ValueError
            domains = json.loads(definition[1])["parameter_domains"]["tts"]
            binding_codepoint_limit = domains["max_input_codepoints"]
            if type(binding_codepoint_limit) is not int or binding_codepoint_limit < 1:
                raise ValueError
            facts = _approval_facts(
                dict(auth),
                pair,
                source,
                json.loads(artifact_pin)["model"],
                revision,
                binding_codepoint_limit,
                checked_us,
                expiry,
            )
            BuiltinVoiceFacts(facts)
            validate_response("getVoiceRevision", 200, {"body": facts["public_document"]})
            _require_realtime_manifest(
                cursor, json.loads(manifest), facts, voice_revision_id=auth["voice_revision_id"]
            )
        except (
            BuiltinVoicePublicationRejectedError,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
            RecursionError,
        ):
            raise ManagedRealtimePcmApprovalError(_UNVERIFIED) from None
        inserted = insert_if_absent(
            cursor,
            "INSERT INTO speech_builtin_voice_approvals "
            "(approval_id,voice_id,revision,revision_id,binding_revision_id,"
            "source_approval_id,facts,expires_at,probe_authorization_id,result_intent) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                approval_id,
                auth["voice_id"],
                auth["voice_revision"],
                auth["voice_revision_id"],
                auth["binding_revision_id"],
                auth["source_approval_id"],
                Jsonb(facts),
                expiry,
                full.authorization_id,
                Jsonb(_result_intent(request, pair.references, pair.evidence_digest)),
            ),
        )
        if inserted:
            if to_epoch_us(expiry) <= now_us(clock):
                raise ManagedRealtimePcmApprovalError(_UNVERIFIED)
            return "committed"
        if _replay(cursor, approval_id, full, cancel, request):
            return "replayed"
        raise ManagedRealtimePcmApprovalError(_CONFLICT)

    return store._run(operation, preserve=(ManagedRealtimePcmApprovalError,))
