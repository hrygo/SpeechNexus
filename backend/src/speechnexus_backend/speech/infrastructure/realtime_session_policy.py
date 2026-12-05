"""Resolve a realtime session from published PostgreSQL facts in its write transaction."""

from __future__ import annotations

from typing import Any, Literal

from speechnexus_contracts.realtime import parse as parse_realtime

from speechnexus_backend.speech.application.effective_configuration import effective_configuration
from speechnexus_backend.speech.application.profile_documents import decode_document
from speechnexus_backend.speech.domain.admission import AdmissionRejectedError
from speechnexus_backend.speech.domain.configuration import document_digest, revision_number
from speechnexus_backend.speech.domain.profile_drafts import ProfileUnavailableError
from speechnexus_backend.speech.domain.profile_publications import PublishedProfile
from speechnexus_backend.speech.domain.publications import Publication, PublicationUnavailableError
from speechnexus_backend.speech.domain.realtime_sessions import (
    REALTIME_PUBLIC_MAX_MESSAGE_BYTES,
    SessionCreateIntent,
    SessionPlan,
    SessionRejectedError,
    SessionUnavailableError,
    supported_realtime_roles,
)
from speechnexus_backend.speech.infrastructure.binding_publication_evidence_sql import find_evidence
from speechnexus_backend.speech.infrastructure.model_catalog_sql import read_catalog_state
from speechnexus_backend.speech.infrastructure.profile_drafts_sql import ProfileCursor
from speechnexus_backend.speech.infrastructure.profile_publications_sql import read_publication
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    ApprovedRealtimeDuplexRecipe,
    ApprovedRealtimeRecipe,
    combine_realtime_plans,
    matches_realtime_plan,
)
from speechnexus_backend.speech.infrastructure.realtime_voice_facts_postgres import (
    read_realtime_instance,
    require_realtime_voice,
)
from speechnexus_backend.speech.infrastructure.speech_facts_postgres import SpeechFactsView

type _Lane = Literal["asr", "tts"]
_LANES: tuple[_Lane, ...] = ("asr", "tts")
_SAMPLE_RATE_HZ = 24_000
_PCM = {"encoding": "pcm_s16le", "sample_rate_hz": _SAMPLE_RATE_HZ, "channels": 1}
_SUPPORTED_OVERRIDES = frozenset({"language", "max_segment_ms"})
_MEDIA = {"asr": "input", "tts": "output"}
_OUTPUT_FORMATS = {"asr": ("transcript_format", "json"), "tts": ("audio_format", "pcm")}
_CAPABILITIES = {
    "asr": frozenset({"audio.pcm_stream", "asr.full_segment_review"}),
    "tts": frozenset({"audio.pcm_stream", "tts.streaming_text", "tts.reusable_voice"}),
}
_TTS_FIXED = {
    "text_commit_mode": "explicit",
    "audio_delivery": "chunked",
    "speed": 1,
    "pronunciation_revision": None,
    "instructions": None,
    "seed": None,
}


class _SessionFacts(SpeechFactsView):
    """Use the session transaction's cursor for existing workspace and binding reads."""

    def __init__(self, cursor: ProfileCursor) -> None:
        self._cursor = cursor

    def _read(self, query: str, parameters: tuple[object, ...]) -> list[dict[str, Any]]:
        self._cursor.execute(query, parameters)
        return self._cursor.fetchall()


def _workspace_policy_revision(cursor: ProfileCursor, workspace_id: str) -> int:
    try:
        workspace = _SessionFacts(cursor).workspace(workspace_id)
    except PublicationUnavailableError, KeyError, TypeError, ValueError:
        raise SessionUnavailableError from None
    if workspace is None:
        raise SessionRejectedError("workspace_not_found")
    if not workspace.active:
        raise SessionRejectedError("workspace_disabled")
    return workspace.policy_revision


def _validate_request(request: dict[str, Any]) -> tuple[_Lane, ...]:
    modalities = request["modalities"]
    audio, overrides = request.get("audio", {}), request.get("overrides", {})
    lanes = tuple(lane for lane in _LANES if lane in modalities)
    media = {_MEDIA[lane] for lane in lanes}
    if (
        not lanes
        or len(lanes) != len(modalities)
        or set(request["models"]) != set(lanes)
        or not set(audio) <= media
        or not set(overrides) <= set(lanes)
        or ("voice" in request) != ("tts" in lanes)
        or request.get("constraints", {}).get("allow_degradation", False)
    ):
        raise SessionRejectedError("unsupported_parameter")
    try:
        for direction in media:
            parse_realtime("PcmDescriptor", audio.get(direction, _PCM))
    except ValueError:
        raise SessionRejectedError("unsupported_parameter") from None
    return lanes


def _validate_profile_configuration(profile: dict[str, Any], lanes: tuple[_Lane, ...]) -> None:
    formats = dict(_OUTPUT_FORMATS[lane] for lane in lanes)
    output = profile["parameters"].get("output", {})
    capabilities = frozenset().union(*(_CAPABILITIES[lane] for lane in lanes))
    if (
        output.get("save_artifacts", False)
        or any(
            key not in formats or value != formats[key]
            for key, value in output.items()
            if key != "save_artifacts"
        )
        or any(
            capability["required"]
            and ("constraint" in capability or capability["capability"] not in capabilities)
            for capability in profile["required_capabilities"]
        )
    ):
        raise SessionRejectedError("profile_not_eligible")


def _asr_parameters(
    profile: dict[str, Any],
    binding_domain: dict[str, Any],
    overrides: dict[str, Any],
    max_segment_ms: int,
) -> dict[str, Any]:
    parameters = profile["parameters"]
    asr = dict(parameters["asr"])
    if (
        asr["turn_detection"]["mode"] != "manual"
        or asr["finalization"] != "full_segment"
        or asr["alignment"] != "off"
        or asr["diarization"] != "off"
        or asr["rollback_tokens"] != 0
        or asr.get("vocabulary_set_revision") is not None
    ):
        raise SessionRejectedError("profile_not_eligible")

    for name, value in overrides.items():
        path = f"asr.{name}"
        if name not in _SUPPORTED_OVERRIDES or path not in profile["override_allowlist"]:
            raise SessionRejectedError("unsupported_parameter")
        bounds = profile["override_ranges"].get(path, {})
        if (
            ("enum" in bounds and value not in bounds["enum"])
            or ("minimum" in bounds and (type(value) is not int or value < bounds["minimum"]))
            or ("maximum" in bounds and (type(value) is not int or value > bounds["maximum"]))
        ):
            raise SessionRejectedError("unsupported_parameter")
        asr[name] = value

    if (
        asr["language"] not in binding_domain["languages"]
        or asr["finalization"] not in binding_domain["finalization_modes"]
        or asr["alignment"] not in binding_domain["alignment_modes"]
        or asr["diarization"] not in binding_domain["diarization_modes"]
        or not asr["preview_interval_ms"]
        <= asr["max_segment_ms"]
        <= min(max_segment_ms, binding_domain["max_segment_ms"])
    ):
        raise SessionRejectedError("unsupported_parameter" if overrides else "profile_not_eligible")
    return asr


def _tts_parameters(
    profile: dict[str, Any], binding: dict[str, Any], overrides: dict[str, Any]
) -> dict[str, Any]:
    parameters = profile["parameters"]
    tts = dict(parameters["tts"])
    for optional in ("pronunciation_revision", "instructions", "seed"):
        tts.setdefault(optional, None)
    if any(tts[key] != value for key, value in _TTS_FIXED.items()):
        raise SessionRejectedError("profile_not_eligible")
    # The public TTS lane freezes the profile; a caller may state the two fixed wire modes.
    if any(
        key not in ("text_commit_mode", "audio_delivery") or tts[key] != value
        for key, value in overrides.items()
    ):
        raise SessionRejectedError("unsupported_parameter")
    if (
        tts["language"] not in binding["languages"]
        or "pcm" not in binding["audio_formats"]
        or _PCM["sample_rate_hz"] not in binding["sample_rates_hz"]
        or tts["text_commit_mode"] not in binding["text_commit_modes"]
        or tts["audio_delivery"] not in binding["audio_delivery_modes"]
        or tts["planner"]["max_chars"] < 1
        or binding["max_input_codepoints"] < 1
    ):
        raise SessionRejectedError("profile_not_eligible")
    return tts


class PostgresRealtimeSessionPolicy:
    """Freeze published configuration for the later WebSocket admission transaction."""

    def __init__(
        self,
        *,
        max_segment_ms: int = 30_000,
        max_session_duration_ms: int = 600_000,
        tts_recipe: ApprovedRealtimeRecipe | None = None,
        duplex_recipe: ApprovedRealtimeDuplexRecipe | None = None,
    ) -> None:
        if (
            type(max_segment_ms) is not int
            or not 1000 <= max_segment_ms <= 30_000
            or type(max_session_duration_ms) is not int
            or max_session_duration_ms < 60_000
            or (tts_recipe is not None and tts_recipe.tts is None)
            or (duplex_recipe is not None and duplex_recipe.profile is None)
        ):
            raise ValueError("Invalid realtime policy limits")
        self._max_segment_ms = max_segment_ms
        self._max_session_duration_ms = max_session_duration_ms
        self._tts_recipe = tts_recipe
        self._duplex_recipe = duplex_recipe

    def check_workspace(self, cursor: ProfileCursor, workspace_id: str) -> None:
        _workspace_policy_revision(cursor, workspace_id)

    def resolve(self, cursor: ProfileCursor, intent: SessionCreateIntent) -> SessionPlan:
        try:
            return self._resolve(cursor, intent)
        except SessionRejectedError:
            raise
        except (
            ProfileUnavailableError,
            PublicationUnavailableError,
            KeyError,
            TypeError,
            ValueError,
            RecursionError,
            OverflowError,
        ):
            raise SessionUnavailableError from None

    def _resolve(self, cursor: ProfileCursor, intent: SessionCreateIntent) -> SessionPlan:
        request = intent.request
        lanes = _validate_request(request)
        duplex = len(lanes) == 2
        approved_duplex = self._duplex_recipe if duplex else None
        profile_ref = request["profile"]
        tts_recipe: ApprovedRealtimeRecipe | None
        if duplex:
            if approved_duplex is None:
                raise SessionRejectedError("model_binding_task_not_supported")
            if (profile_ref["id"], profile_ref["revision"]) != approved_duplex.profile:
                raise SessionRejectedError("profile_not_eligible")
            tts_recipe = approved_duplex.tts
        else:
            tts_recipe = self._tts_recipe
        if "tts" in lanes and tts_recipe is None:
            raise SessionRejectedError("model_binding_task_not_supported")
        workspace_policy = _workspace_policy_revision(cursor, intent.workspace_id)
        catalog_revision = int(read_catalog_state(cursor)["catalog_revision"])

        publication = read_publication(cursor, profile_ref["id"], profile_ref["revision"])
        if publication is None or publication.status != "published":
            raise SessionRejectedError("profile_not_published")
        validation = decode_document(publication.validation)
        if (validation["profile_id"], validation["revision"]) != (
            publication.draft.profile_id,
            publication.draft.revision,
        ):
            raise SessionUnavailableError
        profile = decode_document(publication.draft.definition)
        if (
            profile["kind"] != ("duplex" if duplex else lanes[0])
            or "realtime" not in profile["execution_classes"]
            or profile["release_tier"] != "production"
            or validation["status"] != "production"
        ):
            raise SessionRejectedError("profile_not_eligible")
        _validate_profile_configuration(profile, lanes)
        plans = [
            self._resolve_lane(
                cursor,
                intent,
                publication,
                profile,
                kind,
                workspace_policy=workspace_policy,
                catalog_revision=catalog_revision,
                tts_recipe=tts_recipe if kind == "tts" else None,
            )
            for kind in lanes
        ]
        # READ COMMITTED lets same-key waiters observe a committed receipt.
        # Recheck the mutable publication heads/policy before storing a new pin.
        if (
            read_publication(cursor, profile_ref["id"], profile_ref["revision"]) != publication
            or _workspace_policy_revision(cursor, intent.workspace_id) != workspace_policy
            or int(read_catalog_state(cursor)["catalog_revision"]) != catalog_revision
        ):
            raise SessionUnavailableError
        if approved_duplex is not None:
            asr, tts = plans
            return combine_realtime_plans(
                asr, tts, approved_recipe_digest=approved_duplex.approved.recipe_digest
            )
        return plans[0]

    def _resolve_lane(
        self,
        cursor: ProfileCursor,
        intent: SessionCreateIntent,
        publication: PublishedProfile,
        profile: dict[str, Any],
        kind: _Lane,
        *,
        workspace_policy: int,
        catalog_revision: int,
        tts_recipe: ApprovedRealtimeRecipe | None,
    ) -> SessionPlan:
        request = intent.request
        facts = _SessionFacts(cursor)
        binding_ref = request["models"][kind]
        binding = facts.latest_binding(binding_ref["id"])
        if binding is None:
            raise SessionRejectedError("model_binding_not_published")
        pinned = binding.publication
        if pinned.reference != binding_ref:
            raise SessionRejectedError("model_binding_mismatch")
        definition = binding.definition
        tasks = definition["tasks"]
        task_kind = "tts_realtime" if kind == "tts" else "asr_realtime"
        required_tasks = {task_kind} if kind == "tts" else {task_kind, "asr_full_segment_review"}
        if not required_tasks.issubset(tasks):
            raise SessionRejectedError("model_binding_task_not_supported")
        recipe = definition["execution_recipe"]
        roles = set(recipe["stage_roles"])
        if (
            definition["release_tier"] != "production"
            or not supported_realtime_roles(task_kind, roles)
            or not recipe.get("requires_complete_reservation", True)
        ):
            raise SessionRejectedError("model_binding_task_not_supported")
        evidence = find_evidence(cursor, pinned.object_id, pinned.revision)
        if (
            evidence is None
            or evidence.capacity_manifest_digest is None
            or evidence.qualification_report_digest is None
        ):
            raise SessionRejectedError("model_binding_not_published")
        if (
            evidence.revision_id != pinned.revision_id
            or evidence.capacity_manifest_id != recipe["capacity_manifest_id"]
        ):
            raise SessionRejectedError("model_binding_mismatch")

        domains = definition["parameter_domains"][kind]
        overrides = request.get("overrides", {}).get(kind, {})
        voice: Publication | None = None
        if tts_recipe is not None:
            parameters = _tts_parameters(profile, domains, overrides)
            voice = self._voice(facts, request["voice"], tts_recipe)
        else:
            parameters = _asr_parameters(profile, domains, overrides, self._max_segment_ms)
        effective = effective_configuration(
            models={kind: pinned},
            policy_revision=workspace_policy,
            catalog_revision=catalog_revision,
            parameters={kind: parameters},
            voice=voice,
        )
        # Profile publication authority uses its family and revision as the immutable identity.
        effective["profile"] = {
            "id": publication.draft.profile_id,
            "revision": publication.draft.revision,
        }
        limits = {
            "max_input_chunk_ms": 250,
            "max_message_bytes": REALTIME_PUBLIC_MAX_MESSAGE_BYTES,
            "input_credit_samples": _PCM["sample_rate_hz"],
            "output_credit_samples": 0,
            "max_segment_ms": parameters.get("max_segment_ms", self._max_segment_ms),
            "max_session_duration_ms": self._max_session_duration_ms,
        }
        command = {
            "task_kind": task_kind,
            "workspace_id": intent.workspace_id,
            "binding_revision_id": pinned.revision_id,
            "capacity_manifest_id": evidence.capacity_manifest_id,
            "capacity_manifest_digest": evidence.capacity_manifest_digest,
            "qualification_report_id": evidence.qualification_report_id,
            "qualification_report_digest": evidence.qualification_report_digest,
            "recipe_revision": str(revision_number(recipe["recipe_revision"])),
            "stage_roles": list(recipe["stage_roles"]),
            "profile_definition_digest": document_digest(publication.draft.definition),
            "profile_validation_digest": document_digest(publication.validation),
            "constraints": {
                "max_admission_wait_ms": request.get("constraints", {}).get(
                    "max_admission_wait_ms", 0
                ),
                "allow_degradation": False,
            },
        }
        if tts_recipe is not None:
            assert tts_recipe.tts is not None and voice is not None
            max_output_audio_ms = tts_recipe.tts.max_output_audio_ms
            limits.update(
                input_credit_samples=0,
                input_credit_codepoints=min(
                    parameters["planner"]["max_chars"], domains["max_input_codepoints"]
                ),
                max_output_audio_ms=max_output_audio_ms,
                output_credit_samples=max_output_audio_ms * _SAMPLE_RATE_HZ // 1000,
            )
            command.update(
                output=dict(_PCM),
                voice_revision_id=voice.revision_id,
                gateway_policy_digest=tts_recipe.tts.gateway_policy_digest,
            )
        else:
            command["input"] = dict(_PCM)
        plan = SessionPlan(effective, limits, command)
        if tts_recipe is not None:
            self._require_tts_qualification(cursor, intent.workspace_id, tts_recipe, plan)
        return plan

    @staticmethod
    def _voice(
        facts: _SessionFacts, reference: dict[str, Any], recipe: ApprovedRealtimeRecipe
    ) -> Publication:
        pins = recipe.tts
        assert pins is not None
        if reference != {"id": pins.voice_id, "revision": pins.voice_revision}:
            raise SessionRejectedError("voice_not_published")
        voice = facts.voice_for_request(pins.voice_id, int(pins.voice_revision))
        if voice is None or voice.revision_id != pins.voice_revision_id:
            raise SessionRejectedError("voice_not_published")
        return voice

    @staticmethod
    def _require_tts_qualification(
        cursor: ProfileCursor, workspace_id: str, recipe: ApprovedRealtimeRecipe, plan: SessionPlan
    ) -> None:
        if not matches_realtime_plan(workspace_id, plan, recipe):
            raise SessionRejectedError("model_binding_task_not_supported")
        try:
            (stage,) = recipe.stage_pins
            instance = read_realtime_instance(cursor, stage.instance_id)
            require_realtime_voice(cursor, recipe, plan, instance)
        except AdmissionRejectedError as error:
            if error.code == "reconciliation_required":
                raise SessionUnavailableError from None
            raise SessionRejectedError("voice_not_published") from None
