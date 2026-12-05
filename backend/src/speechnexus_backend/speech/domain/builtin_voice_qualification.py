"""The fixed facts an independent qualification producer must attest."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from speechnexus_portable_sql.realtime_fence import (
    QUALIFICATION_REALTIME_PROBE_TEXT,
    QUALIFICATION_REALTIME_SAMPLE_RATE_HZ,
    QUALIFICATION_REALTIME_TERMINAL_EVENTS,
)

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_DIGITS = re.compile(r"[1-9][0-9]{0,18}\Z")
_FIELDS = frozenset(
    {
        "source_approval_id",
        "source_revision",
        "source_digest",
        "qualification_report_id",
        "qualification_report_digest",
        "capacity_manifest_id",
        "capacity_manifest_digest",
        "probe_evidence_digest",
        "verifier_id",
        "verifier_version",
        "required_checks",
        "model_id",
        "model_revision",
        "model_artifact_digest",
        "image_digest",
        "generation",
        "instance_id",
        "host_node_id",
        "gateway_id",
        "gateway_policy_revision_id",
        "gateway_policy_digest",
        "binding_id",
        "binding_revision",
        "binding_revision_id",
        "native_speaker_id",
        "checked_at_us",
        "expires_at_us",
        "public_document",
        "qualified_capabilities",
    }
)
_DIGEST_FIELDS = frozenset(
    {
        "source_digest",
        "qualification_report_digest",
        "capacity_manifest_digest",
        "probe_evidence_digest",
        "model_artifact_digest",
        "image_digest",
        "gateway_policy_digest",
    }
)
_PROBE_CHECKS = frozenset(
    {
        "source_approved",
        "artifact_integrity",
        "engine_identity",
        "voice_speaker_binding",
        "wav_complete",
        "output_bounds",
        "native_terminal",
        "stop_release",
    }
)
_PROBE_VERIFIER = ("builtin-customvoice-v1", "1")
MANAGED_PCM_VERIFIER = ("builtin-customvoice-realtime-pcm-v1", "1")
MANAGED_PCM_REQUIRED_CHECKS = (_PROBE_CHECKS - {"wav_complete"}) | {
    "pcm_complete",
    "pcm_cancel_after_first_frame",
}
_MANAGED_PCM_FIELDS = _FIELDS | {"managed_realtime_pcm"}

# The operator-attested variant replaces the probe evidence digest with the
# digest of the declaration bundle and carries the attestation that produced it.
# Its key set is disjoint from the probe key set, so a record can never be read
# as the other source: only one of the two producers can have written it.
_OPERATOR_FIELDS = (_FIELDS - {"probe_evidence_digest"}) | {"declaration_digest", "attestation"}
_OPERATOR_DIGEST_FIELDS = (_DIGEST_FIELDS - {"probe_evidence_digest"}) | {"declaration_digest"}
_OPERATOR_CHECKS = frozenset(
    {
        "source_approved",
        "artifact_integrity",
        "engine_identity",
        "voice_speaker_binding",
        "declared_capabilities",
        "instance_registration",
        "attestation_window",
        "gateway_policy",
    }
)
_OPERATOR_VERIFIER = ("operator-attested-customvoice-v1", "1")
_OPERATOR_ATTESTATION_FIELDS = frozenset(
    {
        "kind",
        "attestation_id",
        "approval_id",
        "declared_by",
        "declaration_digest",
        "template_digest",
        "lifecycle_digest",
        "image_digest",
        "model_artifact_digest",
        "instance_id",
        "instance_generation",
        "fencing_token",
        "observed_at_us",
        "expires_at_us",
    }
)


def managed_pcm_capabilities() -> dict[str, Any]:
    """The two fixed probes certify one bounded PCM capability."""
    return {
        "languages": ["en"],
        "sample_rates_hz": [QUALIFICATION_REALTIME_SAMPLE_RATE_HZ],
        "audio_formats": ["pcm"],
        "modes": ["chunked"],
        "max_input_codepoints": len(QUALIFICATION_REALTIME_PROBE_TEXT),
    }


@dataclass(frozen=True, slots=True)
class BuiltinVoiceFacts:
    """Validation is structural; only a separate trusted producer may attest facts."""

    value: dict[str, Any]

    def __post_init__(self) -> None:
        v = self.value
        if type(v) is not dict:
            raise ValueError("incomplete qualification facts")
        if set(v) == _OPERATOR_FIELDS:
            digest_fields, free_fields = _OPERATOR_DIGEST_FIELDS, _OPERATOR_FIELDS
            expected_verifier, required = _OPERATOR_VERIFIER, _OPERATOR_CHECKS
        elif set(v) == _MANAGED_PCM_FIELDS:
            digest_fields, free_fields = _DIGEST_FIELDS, _MANAGED_PCM_FIELDS
            expected_verifier, required = MANAGED_PCM_VERIFIER, MANAGED_PCM_REQUIRED_CHECKS
        elif set(v) == _FIELDS:
            digest_fields, free_fields = _DIGEST_FIELDS, _FIELDS
            expected_verifier, required = _PROBE_VERIFIER, _PROBE_CHECKS
        else:
            raise ValueError("incomplete qualification facts")
        for name in free_fields - {
            "required_checks",
            "public_document",
            "qualified_capabilities",
            "checked_at_us",
            "expires_at_us",
            "attestation",
            "managed_realtime_pcm",
        }:
            if not isinstance(v[name], str) or not v[name] or len(v[name]) > 512:
                raise ValueError("invalid qualification fact")
        if any(_DIGEST.fullmatch(v[name]) is None for name in digest_fields):
            raise ValueError("invalid evidence digest")
        if (
            v["native_speaker_id"] != "Vivian"
            or v["model_id"] != "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
        ):
            raise ValueError("unsupported builtin voice")
        if not re.fullmatch(r"[1-9][0-9]{0,18}", v["binding_revision"]):
            raise ValueError("invalid binding revision")
        if (
            any(type(v[x]) is not int or v[x] <= 0 for x in ("checked_at_us", "expires_at_us"))
            or v["expires_at_us"] <= v["checked_at_us"]
        ):
            raise ValueError("invalid qualification validity")
        checks = v["required_checks"]
        verifier = (v["verifier_id"], v["verifier_version"])
        if verifier != expected_verifier:
            raise ValueError("unsupported verifier")
        if not isinstance(checks, list) or len(checks) != len(required) or set(checks) != required:
            raise ValueError("invalid required checks")
        if verifier == _OPERATOR_VERIFIER:
            self._require_attestation(v)
        if type(v["qualified_capabilities"]) is not dict:
            raise ValueError("invalid qualified capabilities")
        document = v["public_document"]
        if type(document) is not dict:
            raise ValueError("invalid voice document")
        if verifier == MANAGED_PCM_VERIFIER:
            self._require_managed_pcm(v)
        if document.get("source") != {
            "type": "builtin",
            "draft_id": None,
            "draft_revision": None,
            "source_asset_digest": None,
        }:
            raise ValueError("invalid builtin source")
        if document.get("status") != "published" or document.get("model_binding") != {
            "id": v["binding_id"],
            "revision": v["binding_revision"],
        }:
            raise ValueError("voice binding mismatch")
        validation = document.get("validation")
        if (
            not isinstance(validation, dict)
            or validation.get("validation_id") != v["qualification_report_id"]
        ):
            raise ValueError("voice validation mismatch")
        checked_at = datetime.fromisoformat(validation["checked_at"].replace("Z", "+00:00"))
        if checked_at.tzinfo is None:
            raise ValueError("voice validation time missing timezone")
        delta = checked_at.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
        if (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds != v[
            "checked_at_us"
        ]:
            raise ValueError("voice validation time mismatch")

    @staticmethod
    def _require_managed_pcm(v: dict[str, Any]) -> None:
        authority = v["managed_realtime_pcm"]
        caps = managed_pcm_capabilities()
        public_caps = v["public_document"].get("capabilities")
        public_limit = (
            public_caps.get("max_input_codepoints") if isinstance(public_caps, dict) else None
        )
        if (
            type(authority) is not dict
            or set(authority) != {"fencing_token", "observations"}
            or not isinstance(authority["fencing_token"], str)
            or not _DIGITS.fullmatch(authority["fencing_token"])
            or v["qualified_capabilities"] != caps
            or type(public_limit) is not int
            or not 1 <= public_limit <= caps["max_input_codepoints"]
            or public_caps != {**caps, "max_input_codepoints": public_limit}
        ):
            raise ValueError("invalid managed PCM qualification facts")
        observations = authority["observations"]
        if type(observations) is not dict or set(observations) != set(
            QUALIFICATION_REALTIME_TERMINAL_EVENTS
        ):
            raise ValueError("invalid managed PCM observation references")
        authorization_ids = set()
        for reference in observations.values():
            if (
                type(reference) is not dict
                or set(reference) != {"authorization_id", "evidence_digest"}
                or not isinstance(reference["authorization_id"], str)
                or not 1 <= len(reference["authorization_id"]) <= 128
                or not isinstance(reference["evidence_digest"], str)
                or not _DIGEST.fullmatch(reference["evidence_digest"])
            ):
                raise ValueError("invalid managed PCM observation reference")
            authorization_ids.add(reference["authorization_id"])
        if len(authorization_ids) != len(observations):
            raise ValueError("managed PCM requires distinct observations")

    @staticmethod
    def _require_attestation(v: dict[str, Any]) -> None:
        """The operator variant must describe itself consistently, not by label only."""
        attestation = v["attestation"]
        if type(attestation) is not dict or set(attestation) != _OPERATOR_ATTESTATION_FIELDS:
            raise ValueError("invalid attestation facts")
        if attestation["kind"] != "operator_attested":
            raise ValueError("invalid attestation facts")
        if not isinstance(attestation["attestation_id"], str) or not attestation["attestation_id"]:
            raise ValueError("invalid attestation facts")
        if (
            attestation["declaration_digest"] != v["declaration_digest"]
            or attestation["image_digest"] != v["image_digest"]
            or attestation["model_artifact_digest"] != v["model_artifact_digest"]
            or attestation["instance_id"] != v["instance_id"]
            or attestation["instance_generation"] != v["generation"]
            or attestation["observed_at_us"] != v["checked_at_us"]
            or attestation["expires_at_us"] != v["expires_at_us"]
        ):
            raise ValueError("attestation facts disagree with qualification")
        if any(
            _DIGEST.fullmatch(attestation[name]) is None
            for name in ("declaration_digest", "template_digest", "lifecycle_digest")
        ):
            raise ValueError("invalid attestation digest")
        if (
            type(attestation["observed_at_us"]) is not int
            or type(attestation["expires_at_us"]) is not int
        ):
            raise ValueError("invalid attestation window")
        if not isinstance(attestation["declared_by"], str) or not attestation["declared_by"]:
            raise ValueError("invalid attestation facts")
        if not isinstance(attestation["fencing_token"], str) or not _DIGITS.fullmatch(
            attestation["fencing_token"]
        ):
            raise ValueError("invalid attestation facts")
        if not isinstance(attestation["approval_id"], str) or not attestation["approval_id"]:
            raise ValueError("invalid attestation facts")
