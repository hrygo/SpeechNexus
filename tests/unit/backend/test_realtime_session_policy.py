from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from speechnexus_backend.speech.application.profile_documents import encode_document
from speechnexus_backend.speech.domain.configuration import document_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    SessionCreateIntent,
    SessionRejectedError,
    SessionUnavailableError,
)
from speechnexus_backend.speech.infrastructure.realtime_session_policy import (
    PostgresRealtimeSessionPolicy,
)

_DIGEST = "sha256:" + "a" * 64


class CatalogueCursor:
    def __init__(self) -> None:
        self.workspace_state = "active"
        self.profile_state = "published"
        self.profile_validation_status = "production"
        self.evidence_digest: str | None = _DIGEST
        self.evidence_manifest = "manifest-realtime"
        self.binding: dict[str, Any] = {
            "release_tier": "production",
            "tasks": ["asr_realtime", "asr_full_segment_review"],
            "execution_recipe": {
                "capacity_manifest_id": "manifest-realtime",
                "recipe_revision": "7",
                "stage_roles": ["asr_preview", "asr_review"],
                "requires_complete_reservation": True,
            },
            "parameter_domains": {
                "asr": {
                    "languages": ["en", "zh"],
                    "finalization_modes": ["full_segment"],
                    "alignment_modes": ["off"],
                    "diarization_modes": ["off"],
                    "max_segment_ms": 10000,
                }
            },
        }
        self.profile: dict[str, Any] = {
            "kind": "asr",
            "display_name": "Manual ASR",
            "release_tier": "production",
            "execution_classes": ["realtime"],
            "required_capabilities": [{"capability": "asr.full_segment_review", "required": True}],
            "override_allowlist": ["asr.language", "asr.max_segment_ms"],
            "override_ranges": {"asr.max_segment_ms": {"minimum": 2000, "maximum": 9000}},
            "parameters": {
                "asr": {
                    "language": "en",
                    "finalization": "full_segment",
                    "preview_interval_ms": 500,
                    "max_segment_ms": 8000,
                    "rollback_tokens": 0,
                    "turn_detection": {"mode": "manual", "silence_duration_ms": 400},
                    "alignment": "off",
                    "diarization": "off",
                    "vocabulary_set_revision": None,
                    "final_deadline_ms": 2000,
                    "auxiliary_deadline_ms": 5000,
                },
                "output": {"transcript_format": "json", "save_artifacts": False},
            },
        }
        self._result: list[dict[str, Any]] = []

    @property
    def rowcount(self) -> int:
        return len(self._result)

    def execute(self, query: str, parameters: tuple[object, ...] = ()) -> None:
        if "FROM speech_workspaces " in query:
            self._result = (
                [{"workspace_state": self.workspace_state, "policy_revision": 4}]
                if parameters == ("workspace-other",)
                else []
            )
        elif "FROM speech_profile_publications " in query:
            assert parameters == ("manual-asr", "3")
            validation = encode_document(
                {
                    "profile_id": "manual-asr",
                    "revision": "3",
                    "validation_report_id": "reviewed-profile",
                    "validated_at": "2026-12-02T00:00:00Z",
                    "status": self.profile_validation_status,
                    "evidence_digest": _DIGEST,
                }
            ).decode()
            self._result = [
                {
                    "validation_json": validation,
                    "validation_digest": document_digest(validation.encode()),
                    "published_at_us": 1,
                    "status": self.profile_state,
                    "retired_at_us": 2 if self.profile_state == "retired" else None,
                    "disabled_reason": None,
                }
            ]
        elif "FROM speech_profile_revisions " in query:
            assert parameters == ("manual-asr", "3")
            definition = encode_document(self.profile).decode()
            self._result = [
                {
                    "profile_id": "manual-asr",
                    "revision": "3",
                    "definition_json": definition,
                    "definition_digest": document_digest(definition.encode()),
                    "created_at_us": 0,
                }
            ]
        elif "FROM speech_publications AS p " in query:
            assert parameters == ("stream-asr", None, None)
            self._result = [
                {
                    "kind": "binding",
                    "object_id": "stream-asr",
                    "revision": "8",
                    "revision_id": "binding-stream-asr-8",
                    "published_at_us": 2,
                    "definition_json": json.dumps(self.binding),
                }
            ]
        elif "FROM speech_binding_publication_evidence " in query:
            assert parameters == ("stream-asr", "8")
            self._result = [
                {
                    "object_id": "stream-asr",
                    "revision": "8",
                    "revision_id": "binding-stream-asr-8",
                    "capacity_manifest_id": self.evidence_manifest,
                    "qualification_report_id": "reviewed-release",
                    "evidence_source": "operator_cli",
                    "recorded_at_us": 2,
                    "capacity_manifest_digest": _DIGEST,
                    "qualification_report_digest": self.evidence_digest,
                }
            ]
        elif "FROM speech_catalog_state " in query:
            self._result = [{"catalog_revision": 6, "generated_at_us": 2}]
        else:
            raise AssertionError(query)

    def fetchall(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._result)


def _intent(**changes: Any) -> SessionCreateIntent:
    return SessionCreateIntent(
        "deployment-test",
        "workspace-other",
        None,
        _DIGEST,
        30,
        {
            "modalities": ["asr"],
            "profile": {"id": "manual-asr", "revision": "3"},
            "models": {"asr": {"id": "stream-asr", "revision": "8"}},
            **changes,
        },
    )


def test_resolver_pins_exact_reviewed_revisions_and_effective_policy() -> None:
    cursor = CatalogueCursor()
    policy = PostgresRealtimeSessionPolicy(max_segment_ms=9000, max_session_duration_ms=120000)
    plan = policy.resolve(
        cursor,
        _intent(
            overrides={"asr": {"language": "zh", "max_segment_ms": 8500}},
            constraints={"max_admission_wait_ms": 100},
        ),
    )

    assert plan.effective_configuration["models"] == {"asr": {"id": "stream-asr", "revision": "8"}}
    assert plan.effective_configuration["profile"] == {"id": "manual-asr", "revision": "3"}
    assert plan.effective_configuration["policy_revision"] == "4"
    assert plan.effective_configuration["catalog_revision"] == "6"
    assert plan.effective_configuration["parameters"]["asr"]["language"] == "zh"
    assert plan.limits["max_segment_ms"] == 8500
    assert plan.limits["max_session_duration_ms"] == 120000
    assert plan.limits["output_credit_samples"] == 0
    assert plan.command["binding_revision_id"] == "binding-stream-asr-8"
    assert plan.command["capacity_manifest_id"] == "manifest-realtime"
    assert plan.command["qualification_report_digest"] == _DIGEST
    assert plan.command["constraints"]["max_admission_wait_ms"] == 100


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("workspace_state", "disabled", "workspace_disabled"),
        ("profile_state", "retired", "profile_not_published"),
        ("profile_validation_status", "experimental", "profile_not_eligible"),
        ("evidence_digest", None, "model_binding_not_published"),
        ("evidence_manifest", "wrong-manifest", "model_binding_mismatch"),
    ],
)
def test_resolver_refuses_ineligible_catalogue_facts(field: str, value: Any, code: str) -> None:
    cursor = CatalogueCursor()
    setattr(cursor, field, value)

    with pytest.raises(SessionRejectedError, match=f"^{code}$"):
        PostgresRealtimeSessionPolicy().resolve(cursor, _intent())


def test_same_model_with_only_a_file_task_cannot_create_a_realtime_session() -> None:
    cursor = CatalogueCursor()
    cursor.binding["tasks"] = ["asr_file"]

    with pytest.raises(SessionRejectedError, match=r"^model_binding_task_not_supported$"):
        PostgresRealtimeSessionPolicy().resolve(cursor, _intent())


@pytest.mark.parametrize(
    "changes",
    [
        {"modalities": ["asr", "tts"]},
        {"voice": {"id": "a-voice", "revision": "1"}},
        {"audio": {"output": {"encoding": "pcm_s16le", "sample_rate_hz": 24000, "channels": 1}}},
        {"overrides": {"asr": {"finalization": "streaming_finalize"}}},
        {"overrides": {"asr": {"max_segment_ms": 9500}}},
        {"overrides": {"asr": {"language": "fr"}}},
        {"constraints": {"allow_degradation": True}},
    ],
)
def test_resolver_does_not_ignore_unsupported_input(changes: dict[str, Any]) -> None:
    with pytest.raises(SessionRejectedError, match=r"^unsupported_parameter$"):
        PostgresRealtimeSessionPolicy().resolve(CatalogueCursor(), _intent(**changes))


def test_resolver_preserves_unreadable_catalogue_as_unknown() -> None:
    cursor = CatalogueCursor()
    cursor.binding.pop("execution_recipe")

    with pytest.raises(SessionUnavailableError):
        PostgresRealtimeSessionPolicy().resolve(cursor, _intent())
