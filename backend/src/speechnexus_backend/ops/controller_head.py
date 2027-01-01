"""Ask the node controller which generation it actually prepared.

Re-exports the shared pure controller-head consultation and generation-adoption
decision rules from ``speechnexus_backend.speech.application.runtime_invariants``
so offline ``ops/`` CLIs and long-running ``workers/`` share one authoritative
definition point without ``workers -> ops`` cross-plane imports.
"""

from __future__ import annotations

from speechnexus_backend.speech.application.runtime_invariants import (
    _HEAD_PATH,
    _MAX_HEAD_BYTES,
    _STOP_EVIDENCE_WORDS,
    ADOPTION_ADOPTABLE,
    ADOPTION_ALIGNED,
    ADOPTION_COMMAND,
    ADOPTION_REFUSED,
    CONTROLLER_TOKEN_VARIABLE,
    CONTROLLER_URL_VARIABLE,
    PREVIOUS_STOP_EVIDENCE_KINDS,
    PREVIOUS_STOP_MISSING,
    PREVIOUS_STOPPED,
    PREVIOUS_VOIDED,
    ControllerConsultationError,
    ControllerEndpoint,
    GenerationAdoptionDecision,
    NodeInstanceHead,
    _generations,
    configured_endpoint,
    decide_generation_adoption,
    generation_disagreement,
    read_head,
)

__all__ = (
    "ADOPTION_ADOPTABLE",
    "ADOPTION_ALIGNED",
    "ADOPTION_COMMAND",
    "ADOPTION_REFUSED",
    "CONTROLLER_TOKEN_VARIABLE",
    "CONTROLLER_URL_VARIABLE",
    "PREVIOUS_STOPPED",
    "PREVIOUS_STOP_EVIDENCE_KINDS",
    "PREVIOUS_STOP_MISSING",
    "PREVIOUS_VOIDED",
    "_HEAD_PATH",
    "_MAX_HEAD_BYTES",
    "_STOP_EVIDENCE_WORDS",
    "ControllerConsultationError",
    "ControllerEndpoint",
    "GenerationAdoptionDecision",
    "NodeInstanceHead",
    "_generations",
    "configured_endpoint",
    "decide_generation_adoption",
    "generation_disagreement",
    "read_head",
)
