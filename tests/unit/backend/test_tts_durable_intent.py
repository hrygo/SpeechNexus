"""Synthetic faults for the private synchronous TTS execution path."""

import copy
import json
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012
from speechnexus_contracts.execution_models import SubmitExecutionRequest

from speechnexus_backend.speech.application.admission import AdmissionService
from speechnexus_backend.speech.application.speech_synthesis import (
    SpeechDeadlineExceededError,
    SpeechOutputLimitExceededError,
    SpeechUnavailableError,
)
from speechnexus_backend.speech.application.transcription import AdmittedExecution
from speechnexus_backend.speech.domain.admission import (
    AdmissionFact,
    AdmissionResult,
    StageAllocation,
    StageReservation,
)
from speechnexus_backend.speech.domain.capacity import PhysicalResources
from speechnexus_backend.speech.domain.speech_synthesis import SpeechFormat, SpeechPlan
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayConnectionError,
    GatewayExecutionClient,
    GatewayRejectedError,
    GatewayServerError,
    GatewayTimeoutError,
)
from speechnexus_backend.speech.infrastructure.gateway_synthesis import GatewaySynthesizer
from speechnexus_backend.speech.infrastructure.tts_admission import (
    PostgresTtsAdmission,
    _identities,
)
from speechnexus_backend.speech.infrastructure.tts_submit import build_tts_submit


def plan() -> SpeechPlan:
    return SpeechPlan(
        request_id="request-test",
        model_id="model-test",
        workspace_id="workspace-test",
        binding_revision_id="binding-test",
        workspace_policy_revision=1,
        text="Synthetic text.",
        voice_id="voice-test",
        voice_revision_id="voice-revision-test",
        voice_revision=2,
        gateway_policy_digest="sha256:" + "a" * 64,
        native_speaker_id="Vivian",
        response_format=SpeechFormat.PCM,
        sample_rate_hz=24000,
        channels=1,
        speed=1.0,
        language="en",
    )


def execution() -> AdmittedExecution:
    identity, _, _, _, submit = _identities("request-test")
    return AdmittedExecution(
        submit,
        "lease-test",
        identity.operation_id,
        identity.attempt_id,
        "stage-test",
        "workspace-test",
        "tts-realtime",
        "host-test",
        "gateway-test",
        "instance-test",
        1,
        "binding-test",
        "policy-test",
        1,
        2_000_000_000_000_000,
    )


def test_command_pins_voice_and_every_effective_parameter() -> None:
    request = build_tts_submit(plan(), execution())
    command = cast(dict[str, Any], request["command"])
    assert request["voice_revision_id"] == "voice-revision-test"
    assert command["resources"]["voice"] == {"id": "voice-test", "revision": "2"}
    assert command["text"] == "Synthetic text."
    assert command["parameters"]["audio_delivery"] == "complete"
    with pytest.raises(ValueError):
        build_tts_submit(replace(plan(), planner_max_chars=2), execution())


def test_short_binding_limit_fits_the_private_planner_contract() -> None:
    bounded = replace(plan(), planner_max_chars=32, text="a" * 32)
    request = build_tts_submit(bounded, execution())
    command = cast(dict[str, Any], request["command"])
    assert command["text"] == bounded.text
    assert command["parameters"]["planner"]["max_chars"] == 40
    with pytest.raises(ValueError, match="planner limit"):
        build_tts_submit(replace(bounded, text="a" * 33), execution())


class Originals:
    def __init__(self, value: dict[str, Any]) -> None:
        self.value = value

    def read(self, identity: Any) -> dict[str, Any] | None:
        return self.value


class Transactions:
    def query_admission(self, identity: Any, *, request_digest: Any = None) -> AdmissionResult:
        stage = StageAllocation(
            "stage-test",
            "lease-test",
            "tts-realtime",
            "host-test",
            "gateway-test",
            "instance-test",
            1,
            1,
            1,
        )
        physical = PhysicalResources(0, 0, 0, 0, 0, 0)
        return AdmissionResult(
            "replayed", identity, AdmissionFact(identity, (StageReservation(stage, physical),), 1)
        )


def test_restart_recovers_stored_plan_and_rejects_changed_intent() -> None:
    bounded = replace(plan(), max_audio_ms=100, max_source_pcm_bytes=4800, max_payload_bytes=4800)
    original = {
        "kind": "tts_file",
        "plan": asdict(bounded),
        "gateway_request": build_tts_submit(bounded, execution()),
    }
    adapter = PostgresTtsAdmission(
        cast(Any, None),
        AdmissionService(cast(Any, Transactions())),
        Originals(original),
        cast(Any, None),
    )
    restored, request = adapter.recover("request-test")
    assert restored == bounded
    assert request == original["gateway_request"]
    assert request["max_output_audio_ms"] == 100
    assert request["sample_rate_hz"] == 24000
    with pytest.raises(SpeechUnavailableError):
        adapter.admit(replace(bounded, max_audio_ms=200))


class Admission:
    def admit(self, value: SpeechPlan) -> SubmitExecutionRequest:
        return build_tts_submit(value, execution())

    def recover(self, request_id: str) -> tuple[SpeechPlan, SubmitExecutionRequest]:
        return plan(), self.admit(plan())


class Gateway:
    def __init__(self) -> None:
        self.submissions: list[SubmitExecutionRequest] = []
        self.committed: dict[str, Any] | None = None

    async def query(self, identity: str) -> Any:
        if self.committed is None:
            raise GatewayRejectedError(
                "not found",
                request_may_have_run=True,
                status_code=404,
                gateway_code="control_execution_not_found",
            )
        return self.committed

    async def query_tts_configuration_evidence(self) -> Any:
        requested = plan()
        admitted = execution()
        return {
            "gateway_policy_digest": requested.gateway_policy_digest,
            "native_speaker_id": requested.native_speaker_id,
            "voice_id": requested.voice_id,
            "voice_revision": str(requested.voice_revision),
            "voice_revision_id": requested.voice_revision_id,
            "policy_revision_id": admitted.policy_revision_id,
            "binding_revision_id": admitted.binding_revision_id,
            "node_id": admitted.host_node_id,
            "gateway_id": admitted.gateway_id,
            "instance_id": admitted.instance_id,
            "instance_generation": admitted.instance_generation,
        }

    async def submit(self, request: SubmitExecutionRequest) -> Any:
        self.submissions.append(request)
        self.committed = {
            key: request[key]
            for key in (
                "submit_intent_id",
                "lease_id",
                "operation_id",
                "attempt_id",
                "stage_id",
                "workspace_id",
                "pool_id",
                "host_node_id",
                "gateway_id",
                "instance_id",
                "instance_generation",
                "binding_revision_id",
                "policy_revision_id",
                "voice_revision_id",
                "fencing_token",
                "command_digest",
            )
        }
        self.committed["execution_state"] = "unknown_quarantined"
        raise GatewayConnectionError("lost reply", request_may_have_run=True)

    async def aclose(self) -> None:
        pass


def test_lost_submit_reply_recovers_original_without_second_execution() -> None:
    bounded = replace(plan(), max_audio_ms=100, max_source_pcm_bytes=4800, max_payload_bytes=4800)

    class OriginalAdmission(Admission):
        def recover(self, request_id: str) -> tuple[SpeechPlan, SubmitExecutionRequest]:
            return bounded, self.admit(bounded)

    gateway = Gateway()
    adapter = GatewaySynthesizer(
        cast(GatewayExecutionClient, gateway), OriginalAdmission(), cast(Any, object())
    )
    try:
        with pytest.raises(SpeechUnavailableError):
            adapter.synthesize(bounded)
        with pytest.raises(SpeechUnavailableError):
            adapter.recover("request-test", timeout_seconds=1)
        assert len(gateway.submissions) == 1
        assert gateway.submissions[0] == build_tts_submit(bounded, execution())
        assert gateway.submissions[0]["max_output_audio_ms"] == 100
    finally:
        adapter.close()


def test_commit_then_lost_admission_reply_reloads_full_frozen_request() -> None:
    import json

    from speechnexus_backend.speech.domain.admission import unknown
    from speechnexus_backend.speech.infrastructure.transcription_admission import (
        LiveTranscriptionFacts,
    )
    from speechnexus_backend.speech.infrastructure.tts_admission import TtsRecipe
    from tests.fake.admission import APPROVED
    from tests.fake.runtime_intents import NOW

    class Store:
        body: dict[str, Any] | None = None
        saved: Any = None
        calls = 0

        def read(self, identity: Any) -> dict[str, Any] | None:
            return self.body

        def admit_recipe(self, command: Any) -> AdmissionResult:
            self.calls += 1
            self.saved = command
            self.body = json.loads(command.business_command.document)
            return unknown(command.request.identity)

        def query_admission(self, identity: Any, *, request_digest: Any = None) -> AdmissionResult:
            stage = self.saved.request.stages[0]
            fact = AdmissionFact(
                identity, (StageReservation(stage, PhysicalResources(0, 0, 0, 0, 0, 0)),), 1
            )
            return AdmissionResult("replayed", identity, fact)

    class Facts:
        def read(self, value: Any, recipe: Any) -> LiveTranscriptionFacts:
            return LiveTranscriptionFacts(
                NOW,
                1,
                "policy-test",
                1,
                "realtime",
                "scheduler-test",
                7,
                1,
                2,
                "host-test",
                "gateway-test",
            )

    store = Store()
    recipe = TtsRecipe("model-test", "stage-main", "instance-new", 1, APPROVED)
    adapter = PostgresTtsAdmission(
        Facts(), AdmissionService(store), store, recipe, default_language="en"
    )
    requested = replace(
        plan(), language=None, max_audio_ms=100, max_source_pcm_bytes=4800, max_payload_bytes=4800
    )
    request = adapter.admit(requested)
    assert store.body is not None
    assert store.body["gateway_request"] == request
    assert store.body["plan"]["language"] == "en"
    assert store.body["plan"]["max_audio_ms"] == request["max_output_audio_ms"] == 100
    assert store.body["plan"]["max_source_pcm_bytes"] == 4800
    assert store.body["voice"] == {
        "id": "voice-test",
        "revision": 2,
        "revision_id": "voice-revision-test",
    }
    # A later deployment default cannot change a previously committed command.
    restored = PostgresTtsAdmission(
        Facts(), AdmissionService(store), store, recipe, default_language="zh"
    )
    assert restored.admit(requested) == request
    assert restored.recover("request-test")[1] == request
    with pytest.raises(SpeechUnavailableError):
        restored.admit(replace(requested, max_audio_ms=200))
    assert store.calls == 1


@pytest.mark.parametrize(
    "stage,code,diagnostic",
    [
        ("result", "policy_or_resource_disabled", "policy_or_resource_disabled"),
        ("result", "capacity_exhausted", "capacity_exhausted"),
        ("result", "synthetic-private-reason-secret", "unknown_code"),
        ("original", "unused", "original_read"),
        ("facts", "unused", "facts_read"),
        ("recipe", "unused", "recipe_mismatch"),
    ],
)
def test_admission_rejection_logs_original_identity_and_reason_without_content(
    caplog: pytest.LogCaptureFixture,
    stage: str,
    code: str,
    diagnostic: str,
) -> None:
    from types import SimpleNamespace

    from speechnexus_backend.speech.domain.admission import rejected
    from speechnexus_backend.speech.infrastructure.transcription_admission import (
        LiveTranscriptionFacts,
    )
    from speechnexus_backend.speech.infrastructure.tts_admission import TtsRecipe
    from tests.fake.admission import APPROVED
    from tests.fake.runtime_intents import NOW

    class Store:
        def read(self, identity: Any) -> None:
            if stage == "original":
                raise SpeechUnavailableError("synthetic-private-origin-secret")

        def admit_recipe(self, command: Any) -> AdmissionResult:
            return rejected(command.request.identity, code)

    facts = LiveTranscriptionFacts(
        NOW,
        1,
        "policy-test",
        1,
        "realtime",
        "scheduler-test",
        7,
        1,
        2,
        "host-test",
        "gateway-test",
    )

    def read_facts(*_: Any) -> LiveTranscriptionFacts:
        if stage == "facts":
            raise SpeechUnavailableError("synthetic-private-origin-secret")
        return facts

    store = Store()
    adapter = PostgresTtsAdmission(
        cast(Any, SimpleNamespace(read=read_facts)),
        AdmissionService(cast(Any, store)),
        store,
        TtsRecipe(
            "other-model" if stage == "recipe" else "model-test",
            "stage-main",
            "instance-new",
            1,
            APPROVED,
        ),
    )
    private = "Synthetic private speech content."
    with pytest.raises(SpeechUnavailableError):
        adapter.admit(replace(plan(), text=private))
    records = [record for record in caplog.records if record.name.endswith("tts_admission")]
    assert len(records) == 1
    message = records[0].getMessage()
    assert _identities(plan().request_id)[0].operation_id in message
    assert diagnostic in message
    if stage == "result":
        assert "rejected" in message
    assert private not in caplog.text
    assert "synthetic-private-reason-secret" not in caplog.text
    assert "synthetic-private-origin-secret" not in caplog.text


def test_new_admission_locks_before_retirement_and_qualification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from types import SimpleNamespace

    from speechnexus_backend.speech.domain.admission import AdmissionRejectedError
    from speechnexus_backend.speech.infrastructure import admission_postgres

    events: list[str] = []

    class Cursor:
        def execute(self, sql: str, parameters: Any = ()) -> None:
            if "coordination_keyed_locks" in sql and "FOR UPDATE" in sql:
                events.append("lock")
            elif "coordination_keyed_locks" in sql or sql.startswith(
                ("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")
            ):
                # 键锁的懒建桶行与保存点控制是这把锁自己的语句,不改变业务次序。
                return
            else:
                events.append("publication")

        def fetchall(self) -> list[dict[str, str]]:
            return [{"revision_id": "voice-revision-test"}]

    def original(*args: Any, **kwargs: Any) -> None:
        events.append("original")
        return

    def qualify(cursor: Any, **kwargs: Any) -> None:
        events.append("qualification")
        assert kwargs == {
            "voice_id": "voice-test",
            "revision": 2,
            "revision_id": "voice-revision-test",
            "binding_revision_id": "binding-test",
            "policy_revision_id": "policy-test",
            "instance_id": "instance-test",
            "instance_generation": 1,
            "host_node_id": "host-test",
            "gateway_id": "gateway-test",
            "command": build_tts_submit(plan(), execution())["command"],
            "sample_rate_hz": 24000,
            "gateway_policy_digest": plan().gateway_policy_digest,
            "native_speaker_id": plan().native_speaker_id,
        }

    monkeypatch.setattr(admission_postgres, "read_original", original)
    body: dict[str, Any] = {
        "kind": "tts_file",
        "plan": {
            "gateway_policy_digest": plan().gateway_policy_digest,
            "native_speaker_id": plan().native_speaker_id,
        },
        "voice": {"id": "voice-test", "revision": 2, "revision_id": "voice-revision-test"},
        "gateway_request": build_tts_submit(plan(), execution()),
    }
    prepared = SimpleNamespace(
        command=SimpleNamespace(
            business_command=SimpleNamespace(document=json.dumps(body)),
            request=SimpleNamespace(
                identity=execution(),
                binding_revision_id="binding-test",
                policy_revision_id="policy-test",
                workspace_id="workspace-test",
                deadline_at_us=execution().deadline_at_us,
                stages=(execution(),),
                authorities=(SimpleNamespace(fencing_token=1),),
            ),
        )
    )
    port = admission_postgres.PostgresAdmissionTransactions(
        cast(Any, None), max_command_bytes=65536, require_builtin_voice=qualify
    )
    port._lock_tts_voice(cast(Any, Cursor()), cast(Any, prepared))
    assert events == ["original", "lock", "original", "publication", "qualification"]
    events.clear()
    body["voice"]["revision"] = 3
    prepared.command.business_command.document = json.dumps(body)
    with pytest.raises(AdmissionRejectedError):
        port._lock_tts_voice(cast(Any, Cursor()), cast(Any, prepared))
    assert events == []
    body["voice"]["revision"] = 2
    prepared.command.business_command.document = json.dumps(body)
    port = admission_postgres.PostgresAdmissionTransactions(
        cast(Any, None), max_command_bytes=65536
    )
    with pytest.raises(AdmissionRejectedError):
        port._lock_tts_voice(cast(Any, Cursor()), cast(Any, prepared))
    assert events == ["original"]


@pytest.mark.parametrize(
    ("wrong_digest", "source_samples", "outage"),
    [
        (False, 2400, None),
        (True, 2400, None),
        (False, 2401, None),
        (True, 2401, None),
        pytest.param(False, 2400, "preflight", id="recover-preflight"),
        pytest.param(False, 2400, "lost-reply", id="recover-original-after-lost-reply"),
        pytest.param(False, 2400, "pending-commit", id="wait-for-original-commit"),
        pytest.param(False, 2400, "query-original", id="recover-original-on-gateway-instruction"),
        pytest.param(False, 2400, "poll-and-receipt", id="recover-poll-and-result"),
        pytest.param(False, 2400, "not-sent", id="retry-proven-unsent-submit"),
        pytest.param(False, 2400, "never-sent", id="limit-proven-unsent-submit-retry"),
        pytest.param(False, 2400, "wrong-replacement", id="reject-replaced-authority"),
        pytest.param(False, 2400, "proxy-404", id="reject-unproven-absence"),
    ],
)
def test_gateway_reads_complete_audio_for_admitted_identity(
    wrong_digest: bool, source_samples: int, outage: str | None
) -> None:
    from speechnexus_gateway.interfaces.execution_payloads import (
        derived_stream_id_for,
        submit_request_from_payload,
    )

    payload = b"\0\0" * 2400
    pre_send_failure = outage in ("not-sent", "never-sent", "wrong-replacement", "proxy-404")
    post_attempts: list[SubmitExecutionRequest] = []

    class SuccessGateway(Gateway):
        query_count = 0
        receipt_count = 0
        authority_checks = 0
        pending_commit: dict[str, Any] | None = None

        async def query_tts_configuration_evidence(self) -> Any:
            self.authority_checks += 1
            evidence = await super().query_tts_configuration_evidence()
            if outage == "wrong-replacement" and self.authority_checks == 2:
                evidence["instance_generation"] = 2
            return evidence

        async def query(self, identity: str) -> Any:
            assert identity == execution().submit_intent_id
            self.query_count += 1
            if outage == "preflight" and self.query_count <= 5:
                if self.query_count == 1:
                    raise GatewayConnectionError("connection down", request_may_have_run=False)
                if self.query_count == 2:
                    raise GatewayTimeoutError("query timed out", request_may_have_run=True)
                raise GatewayServerError(
                    "proxy temporarily unavailable",
                    request_may_have_run=True,
                    status_code=(502, 503, 504)[self.query_count - 3],
                    retryable=True,
                )
            if pre_send_failure and self.committed is None:
                if self.query_count == 2:
                    raise GatewayConnectionError(
                        "replacement is starting", request_may_have_run=False
                    )
                raise GatewayRejectedError(
                    "submit absent on replacement",
                    request_may_have_run=True,
                    status_code=404,
                    gateway_code=(
                        None
                        if outage == "proxy-404" and self.query_count > 1
                        else "control_execution_not_found"
                    ),
                    retryable=False,
                )
            if outage in ("lost-reply", "poll-and-receipt") and self.query_count == 2:
                raise GatewayTimeoutError("original query timed out", request_may_have_run=True)
            if self.pending_commit is not None:
                if self.query_count == 2:
                    raise GatewayRejectedError(
                        "original commit still in flight",
                        request_may_have_run=True,
                        status_code=404,
                        gateway_code="control_execution_not_found",
                        retryable=False,
                    )
                self.committed = self.pending_commit
                self.pending_commit = None
            return await super().query(identity)

        async def submit(self, request: SubmitExecutionRequest) -> Any:
            post_attempts.append(request)
            if outage == "never-sent" or (pre_send_failure and len(post_attempts) == 1):
                raise GatewayConnectionError("connection refused", request_may_have_run=False)
            self.submissions.append(request)
            keys = (
                "submit_intent_id",
                "lease_id",
                "operation_id",
                "attempt_id",
                "stage_id",
                "workspace_id",
                "pool_id",
                "host_node_id",
                "gateway_id",
                "instance_id",
                "instance_generation",
                "binding_revision_id",
                "policy_revision_id",
                "voice_revision_id",
                "fencing_token",
                "command_digest",
            )
            self.committed = {key: cast(dict[str, Any], request)[key] for key in keys}
            self.committed["execution_state"] = "succeeded"
            if outage == "lost-reply":
                raise GatewayConnectionError("lost reply after commit", request_may_have_run=True)
            if outage == "pending-commit":
                self.pending_commit, self.committed = self.committed, None
                raise GatewayTimeoutError("timed out during commit", request_may_have_run=True)
            if outage == "poll-and-receipt":
                return {**self.committed, "execution_state": "executing"}
            if outage == "query-original":
                raise GatewayServerError(
                    "commit result uncertain",
                    request_may_have_run=True,
                    status_code=503,
                    gateway_code="control_outcome_unknown",
                    recovery="query_original",
                    retryable=False,
                )
            return self.committed

        async def audio_staging_result(self, identity: str) -> dict[str, Any]:
            self.receipt_count += 1
            if outage == "poll-and-receipt" and self.receipt_count == 1:
                raise GatewayServerError(
                    "proxy temporarily unavailable",
                    request_may_have_run=True,
                    status_code=503,
                    retryable=True,
                )
            request = self.submissions[0]
            assert identity == request["submit_intent_id"]
            digest = submit_request_from_payload(
                request, output_stream_id=derived_stream_id_for(request)
            ).request_digest
            if wrong_digest:
                digest = "sha256:" + "f" * 64
            return {
                "submit_intent_id": identity,
                "request_digest": digest,
                "staging_result": {
                    "request_digest": digest,
                    "reference": {"workspace_id": "workspace-test", "byte_length": len(payload)},
                    "storage_version": "version-test",
                    "media_type": "audio/pcm",
                    "audio": {
                        "sample_rate_hz": 24000,
                        "channels": 1,
                        "duration_ms": 100,
                        "source_pcm_samples": source_samples,
                    },
                },
            }

    reads: list[str] = []

    class Results:
        def read(self, reference: Any, storage_version: str) -> bytes:
            assert storage_version == "version-test"
            reads.append(storage_version)
            return payload

    gateway = SuccessGateway()
    adapter = GatewaySynthesizer(
        cast(GatewayExecutionClient, gateway), Admission(), Results(), poll_seconds=0.001
    )
    bounded = replace(plan(), max_audio_ms=100, max_source_pcm_bytes=4800, max_payload_bytes=4800)
    refused = outage in ("never-sent", "wrong-replacement", "proxy-404")
    try:
        if wrong_digest or refused:
            with pytest.raises(SpeechUnavailableError) as denied:
                adapter.synthesize(bounded)
            if outage == "wrong-replacement":
                assert str(denied.value) == "Gateway speech authority is inconsistent"
        elif source_samples > 2400:
            with pytest.raises(SpeechOutputLimitExceededError):
                adapter.synthesize(bounded)
        else:
            audio = adapter.synthesize(bounded)
            assert audio.payload == payload
            assert audio.duration_ms == 100
        frozen = build_tts_submit(bounded, execution())
        assert gateway.submissions == ([] if refused else [frozen])
        assert post_attempts == (
            [frozen, frozen] if outage in ("not-sent", "never-sent") else [frozen]
        )
        assert gateway.authority_checks == (
            2 if outage in ("not-sent", "never-sent", "wrong-replacement") else 1
        )
        assert (
            gateway.query_count
            == {
                None: 1,
                "preflight": 6,
                "lost-reply": 3,
                "pending-commit": 3,
                "query-original": 2,
                "poll-and-receipt": 3,
                "not-sent": 3,
                "never-sent": 4,
                "wrong-replacement": 3,
                "proxy-404": 3,
            }[outage]
        )
        assert gateway.receipt_count == (0 if refused else 2 if outage == "poll-and-receipt" else 1)
        assert len(reads) == (0 if refused or wrong_digest or source_samples > 2400 else 1)
    finally:
        adapter.close()


@pytest.mark.parametrize("fault", ["permanent", "timeout"])
def test_preflight_gateway_failure_does_not_submit(fault: str) -> None:
    class UnavailableGateway(Gateway):
        query_count = 0

        async def query(self, identity: str) -> Any:
            assert identity == execution().submit_intent_id
            self.query_count += 1
            if fault == "permanent":
                raise GatewayServerError(
                    "control store needs reconciliation",
                    request_may_have_run=True,
                    status_code=503,
                    gateway_code="control_reconciliation_required",
                    recovery="reconcile",
                    retryable=False,
                )
            raise GatewayConnectionError("connection down", request_may_have_run=False)

    gateway = UnavailableGateway()
    adapter = GatewaySynthesizer(
        cast(GatewayExecutionClient, gateway), Admission(), cast(Any, object()), poll_seconds=0.001
    )
    try:
        if fault == "permanent":
            with pytest.raises(SpeechUnavailableError):
                adapter.synthesize(plan())
            assert gateway.query_count == 1
        else:
            with pytest.raises(SpeechDeadlineExceededError):
                adapter.synthesize(replace(plan(), timeout_seconds=0.05))
            assert gateway.query_count > 1
        assert gateway.submissions == []
    finally:
        adapter.close()


@pytest.mark.parametrize("slow_phase", ["admission", "query", "recover_expired", "recover_slow"])
def test_deadline_covers_admission_query_and_recovery(slow_phase: str) -> None:
    import asyncio
    import threading
    import time

    from speechnexus_backend.speech.application.speech_synthesis import SpeechDeadlineExceededError

    short_plan = replace(plan(), timeout_seconds=0.01)
    release = threading.Event()
    # Set only by the fakes below, once the blocked work they simulate has really
    # returned. The assertions read these flags instead of measuring how fast the
    # machine happened to be.
    blocked_work_returned = threading.Event()

    class SlowAdmission(Admission):
        def admit(self, value: SpeechPlan) -> SubmitExecutionRequest:
            if slow_phase == "admission":
                time.sleep(0.03)
            return super().admit(value)

        def recover(self, request_id: str) -> tuple[SpeechPlan, SubmitExecutionRequest]:
            if slow_phase == "recover_slow":
                # Long enough that a stalled scheduler cannot end this wait before
                # the test asserts that the blocked call never got to return.
                release.wait(10)
                blocked_work_returned.set()
            request = self.admit(short_plan)
            request["deadline_at"] = "2020-01-01T00:00:00Z"
            return short_plan, request

    class SlowGateway(Gateway):
        calls = 0

        async def query(self, identity: str) -> Any:
            self.calls += 1
            if slow_phase == "query":
                await asyncio.sleep(0.03)
            request = build_tts_submit(short_plan, execution())
            state = "executing" if slow_phase == "recover_expired" else "succeeded"
            return {**request, "execution_state": state}

    class Cancellation:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def request_cancellation(self, operation_id: str, reason: str) -> None:
            self.calls.append((operation_id, reason))

    gateway = SlowGateway()
    cancellation = Cancellation()
    adapter = GatewaySynthesizer(
        cast(GatewayExecutionClient, gateway),
        SlowAdmission(),
        cast(Any, object()),
        cancellation=cancellation,
    )
    try:
        with pytest.raises(SpeechDeadlineExceededError):
            if slow_phase == "recover_expired":
                # The stored execution deadline is in 2020. A budget far above any
                # scheduler delay keeps the wall clock out of the decision: the only
                # reason this call stops is the already-expired execution deadline.
                adapter.recover("request-test", timeout_seconds=30)
            elif slow_phase == "recover_slow":
                adapter.recover("request-test", timeout_seconds=0.01)
            else:
                adapter.synthesize(short_plan)
        if slow_phase in ("admission", "recover_slow"):
            assert gateway.calls == 0
        if slow_phase == "recover_expired":
            # Exactly one observation of the original execution, then stop: the
            # query is what discovers the expired stored deadline, and no poll
            # iteration is allowed after it.
            assert gateway.calls == 1
        if slow_phase == "recover_slow":
            # The recovery budget abandoned a blocked admission call; the blocked
            # work had not returned when the deadline was reported.
            assert not blocked_work_returned.is_set()
        if slow_phase in ("admission", "query"):
            assert len(cancellation.calls) == 1
            assert cancellation.calls[0][1] == "deadline_exceeded"
        else:
            assert cancellation.calls == []
    finally:
        release.set()
        adapter.close()


@pytest.mark.parametrize("missing", [False, True])
def test_original_404_never_submits_without_matching_live_authority(missing: bool) -> None:
    class ChangedGateway(Gateway):
        async def query_tts_configuration_evidence(self) -> Any:
            evidence = await super().query_tts_configuration_evidence()
            evidence["gateway_policy_digest"] = "sha256:" + "f" * 64
            return evidence

    gateway = ChangedGateway()
    adapter = GatewaySynthesizer(
        cast(GatewayExecutionClient, gateway), Admission(), cast(Any, object())
    )
    try:
        original = plan()
        if missing:
            original = replace(original, gateway_policy_digest=None, native_speaker_id=None)
        with pytest.raises(SpeechUnavailableError):
            adapter.synthesize(original)
        assert gateway.submissions == []
    finally:
        adapter.close()


def test_initial_proxy_404_does_not_trigger_an_execution_submit() -> None:
    class ProxyNotFoundGateway(Gateway):
        async def query(self, identity: str) -> Any:
            raise GatewayRejectedError(
                "proxy not found", request_may_have_run=True, status_code=404
            )

    gateway = ProxyNotFoundGateway()
    adapter = GatewaySynthesizer(
        cast(GatewayExecutionClient, gateway), Admission(), cast(Any, object())
    )
    try:
        with pytest.raises(SpeechUnavailableError):
            adapter.synthesize(plan())
        assert gateway.submissions == []
    finally:
        adapter.close()


def test_old_intent_with_existing_execution_does_not_refresh_authority() -> None:
    old = replace(plan(), gateway_policy_digest=None, native_speaker_id=None)

    class OriginalAdmission(Admission):
        def recover(self, request_id: str) -> tuple[SpeechPlan, SubmitExecutionRequest]:
            return old, build_tts_submit(old, execution())

    class ExistingGateway(Gateway):
        async def query_tts_configuration_evidence(self) -> Any:
            pytest.fail("existing original execution must not resolve current authority")

    gateway = ExistingGateway()
    gateway.committed = {
        **build_tts_submit(old, execution()),
        "execution_state": "unknown_quarantined",
    }
    adapter = GatewaySynthesizer(
        cast(GatewayExecutionClient, gateway), OriginalAdmission(), cast(Any, object())
    )
    try:
        with pytest.raises(SpeechUnavailableError):
            adapter.recover("request-test", timeout_seconds=1)
        assert gateway.submissions == []
    finally:
        adapter.close()


def test_old_persisted_plan_without_authority_still_recovers_original_identity() -> None:
    from speechnexus_backend.speech.infrastructure.tts_admission import OriginalTtsRecovery

    old = replace(plan(), gateway_policy_digest=None, native_speaker_id=None)
    stored = asdict(old)
    del stored["gateway_policy_digest"]
    del stored["native_speaker_id"]
    original = {
        "kind": "tts_file",
        "plan": stored,
        "gateway_request": build_tts_submit(old, execution()),
    }
    reader = OriginalTtsRecovery(Originals(original), AdmissionService(cast(Any, Transactions())))
    restored, request = reader.recover("request-test")
    assert restored == old
    assert request == original["gateway_request"]


@pytest.mark.parametrize("state", ["succeeded", "missing", "executing", "wrong_identity"])
def test_expired_original_is_queried_before_recovery_decision(state: str) -> None:
    from speechnexus_contracts.execution_canonical import effective_execution_request

    from speechnexus_backend.speech.application.speech_synthesis import SpeechDeadlineExceededError
    from speechnexus_backend.speech.infrastructure.transcription_submit import command_digest

    payload = b"\0\0" * 2400
    request = build_tts_submit(plan(), execution())
    request["deadline_at"] = "2020-01-01T00:00:00Z"

    class OriginalAdmission(Admission):
        def recover(self, request_id: str) -> tuple[SpeechPlan, SubmitExecutionRequest]:
            return plan(), request

    class OriginalGateway(Gateway):
        queries = 0

        async def query(self, identity: str) -> Any:
            self.queries += 1
            if state == "missing":
                raise GatewayRejectedError(
                    "not found",
                    request_may_have_run=True,
                    status_code=404,
                    gateway_code="control_execution_not_found",
                )
            if state == "wrong_identity":
                return {**request, "lease_id": "lease-other", "execution_state": "succeeded"}
            return {**request, "execution_state": state}

        async def audio_staging_result(self, identity: str) -> Any:
            digest = command_digest(effective_execution_request(request))
            return {
                "submit_intent_id": identity,
                "request_digest": digest,
                "staging_result": {
                    "request_digest": digest,
                    "reference": {"workspace_id": "workspace-test", "byte_length": len(payload)},
                    "storage_version": "version-test",
                    "media_type": "audio/pcm",
                    "audio": {
                        "sample_rate_hz": 24000,
                        "channels": 1,
                        "duration_ms": 100,
                        "source_pcm_samples": 2400,
                    },
                },
            }

    class Results:
        def read(self, reference: Any, storage_version: str) -> bytes:
            return payload

    gateway = OriginalGateway()
    adapter = GatewaySynthesizer(
        cast(GatewayExecutionClient, gateway), OriginalAdmission(), Results()
    )
    try:
        if state == "succeeded":
            assert adapter.recover("request-test", timeout_seconds=1).payload == payload
        elif state == "wrong_identity":
            with pytest.raises(SpeechUnavailableError):
                adapter.recover("request-test", timeout_seconds=1)
        else:
            with pytest.raises(SpeechDeadlineExceededError):
                adapter.recover("request-test", timeout_seconds=1)
        assert gateway.queries == 1
        assert gateway.submissions == []
    finally:
        adapter.close()


@pytest.mark.parametrize("phase", ["query", "receipt", "object"])
def test_recovery_budget_bounds_original_query_and_result_reads(phase: str) -> None:
    import asyncio
    import threading

    from speechnexus_contracts.execution_canonical import effective_execution_request

    from speechnexus_backend.speech.application.speech_synthesis import SpeechDeadlineExceededError
    from speechnexus_backend.speech.infrastructure.transcription_submit import command_digest

    release = threading.Event()
    query_completed = threading.Event()
    receipt_completed = threading.Event()
    read_returned = threading.Event()
    request = build_tts_submit(plan(), execution())
    request["deadline_at"] = "2020-01-01T00:00:00Z"
    payload = b"\0\0" * 2400

    class OriginalAdmission(Admission):
        def recover(self, request_id: str) -> tuple[SpeechPlan, SubmitExecutionRequest]:
            return plan(), request

    class SlowGateway(Gateway):
        async def query(self, identity: str) -> Any:
            if phase == "query":
                # Far longer than the 0.03 s budget; the event below must stay unset.
                await asyncio.sleep(2.0)
                query_completed.set()
            return {**request, "execution_state": "succeeded"}

        async def audio_staging_result(self, identity: str) -> Any:
            if phase == "receipt":
                await asyncio.sleep(2.0)
                receipt_completed.set()
            digest = command_digest(effective_execution_request(request))
            return {
                "submit_intent_id": identity,
                "request_digest": digest,
                "staging_result": {
                    "request_digest": digest,
                    "reference": {"workspace_id": "workspace-test", "byte_length": len(payload)},
                    "storage_version": "version-test",
                    "media_type": "audio/pcm",
                    "audio": {
                        "sample_rate_hz": 24000,
                        "channels": 1,
                        "duration_ms": 100,
                        "source_pcm_samples": 2400,
                    },
                },
            }

    class Results:
        def read(self, reference: Any, storage_version: str) -> bytes:
            if phase == "object":
                # The read is abandoned, never awaited: it only returns once the
                # test releases it, which happens after the assertion below.
                release.wait(5)
                read_returned.set()
            return payload

    gateway = SlowGateway()
    adapter = GatewaySynthesizer(
        cast(GatewayExecutionClient, gateway), OriginalAdmission(), Results()
    )
    try:
        with pytest.raises(SpeechDeadlineExceededError):
            adapter.recover("request-test", timeout_seconds=0.03)
        # Judged from the peer operations, not from how fast this host returned:
        # the budget cancelled the slow step before it could complete, so no
        # state below was ever recorded.
        if phase == "query":
            assert not query_completed.is_set()
        elif phase == "receipt":
            assert not receipt_completed.is_set()
        else:
            # The blocking read is abandoned rather than awaited. If the budget
            # were ignored, recover would wait for it and set this event.
            assert not read_returned.is_set()
        assert gateway.submissions == []
    finally:
        release.set()
        adapter.close()


def test_builtin_command_omits_reference_text_and_matches_the_old_shape() -> None:
    command = cast(dict[str, Any], build_tts_submit(plan(), execution())["command"])
    assert "reference_text" not in command["parameters"]

    schema = json.loads(
        (
            Path(__file__).resolve().parents[3] / "contracts/internal/execution-command.schema.json"
        ).read_text()
    )
    old = copy.deepcopy(schema)
    old["$defs"]["TtsEffectiveParameters"]["properties"].pop("reference_text")
    registry = Registry().with_resources(
        (document["$id"], Resource.from_contents(document, default_specification=DRAFT202012))
        for path in (Path(__file__).resolve().parents[3] / "contracts").rglob("*.json")
        for document in (json.loads(path.read_text()),)
        if "$id" in document
    )
    Draft202012Validator(old, registry=registry).validate(command)
