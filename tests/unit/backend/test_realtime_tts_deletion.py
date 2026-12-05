"""The shared deletion snapshot selects the original realtime TTS scope."""

from typing import Any

import pytest

from speechnexus_backend.speech.domain.deletion import DeletionTarget, Dependency
from speechnexus_backend.speech.infrastructure.deletion_plans_postgres import snapshot_target

_DEPLOYMENT = "deployment-a"
_WORKSPACE = "workspace-a"
_TARGET = DeletionTarget("speech", "operation_content", "operation-a", 1)
_DIGEST = "sha256:" + "a" * 64


class _Rows:
    def __init__(self, facts: dict[str, object] | None) -> None:
        self.facts = facts
        self.calls: list[tuple[object, ...]] = []

    def rows(self, statement: str, args: tuple[object, ...] = ()) -> list[dict[str, Any]]:
        if "FROM speech_workspaces" in statement:
            assert args == (_WORKSPACE,)
            return [{"workspace_id": _WORKSPACE}]
        if "FROM speech_jobs" in statement:
            assert args == (_TARGET.resource_id, _WORKSPACE)
            return []
        assert statement == "SELECT speech_realtime_tts_deletion_facts(?, ?, ?, ?) AS facts"
        self.calls.append(args)
        return [{"facts": self.facts}]


@pytest.mark.parametrize("eligible", [True, False])
def test_operation_plan_binds_private_facts_and_locks_for_confirmation(eligible: bool) -> None:
    facts = {
        "eligible": eligible,
        "already_redacted": False,
        "target_revision": 1,
        "target_digest": _DIGEST,
        "submit_intent_id": "submit-a",
        "submit_version": 4,
        "units": [[0, _DIGEST], [2, _DIGEST]],
    }
    reader = _Rows(facts)
    preview = snapshot_target(reader, _WORKSPACE, _TARGET, deployment_id=_DEPLOYMENT)
    confirmation = snapshot_target(
        reader, _WORKSPACE, _TARGET, deployment_id=_DEPLOYMENT, exclusive=True
    )
    assert reader.calls == [
        (_DEPLOYMENT, _WORKSPACE, _TARGET.resource_id, False),
        (_DEPLOYMENT, _WORKSPACE, _TARGET.resource_id, True),
    ]
    assert preview == confirmation and preview is not None
    assert preview.target == _TARGET
    assert preview.target_digest == _DIGEST
    assert preview.content_snapshot == {"gateway_realtime_tts": facts}
    assert preview.dependencies == (
        () if eligible else (Dependency(_TARGET, "active_execution", "blocks"),)
    )


def test_operation_plan_keeps_realtime_lookup_optional_and_hides_redacted_target() -> None:
    reader = _Rows(
        {"already_redacted": True, "eligible": True, "target_revision": 1, "target_digest": _DIGEST}
    )
    assert snapshot_target(reader, _WORKSPACE, _TARGET) is None
    assert reader.calls == []
    assert snapshot_target(reader, _WORKSPACE, _TARGET, deployment_id=_DEPLOYMENT) is None
    assert len(reader.calls) == 1
