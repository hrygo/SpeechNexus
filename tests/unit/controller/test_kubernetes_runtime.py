"""Cluster adapter: one digest-pinned Pod per generation, readiness from the Pod.

Every test drives the real ``KubernetesApi`` over ``httpx.MockTransport``: the
fake below is a scripted API server, so the assertions cover the JSON the driver
would really submit (image pin, resources, probes, environment) and the requests
it would really make. No cluster and no container daemon is involved.

The mutations these tests are built to catch:

* returning ``ready`` without waiting for the Pod's Ready condition;
* treating an API error while creating the Pod as a prepared instance;
* ignoring ``network_name`` and creating the Pod anyway;
* pinning ``image`` by tag instead of digest;
* writing an ``nvidia.com/gpu`` resource request, which no device plugin on this
  cluster satisfies, so the Pod would stay Pending forever.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
from tests.fake.controller import (
    GIB,
    IMAGE_DIGEST,
    SAMPLE_IMAGE_REFERENCE,
    SAMPLE_INSTANCE_ID,
    InMemoryStopCheckpoints,
    build_request,
    build_reservation,
    build_template,
)
from tests.fake.kubernetes_cluster import (
    NAMESPACE,
    POD_UID,
    REPLACEMENT_POD_UID,
    FakeClock,
    FakeKubernetesCluster,
    api_for,
    pod_from_manifest,
)

from speechnexus_node_controller.application.runtime_control import NodeRuntimeControlService
from speechnexus_node_controller.application.variant_handoff import load_variant_handoff
from speechnexus_node_controller.domain.intents import (
    IntentConflictError,
    MemoryHold,
    ObservedInstanceState,
    RuntimeActionKind,
    RuntimeControllerUnavailableError,
    RuntimeIntentErrorCode,
    RuntimeIntentState,
    RuntimeMemoryVector,
    VariantExclusivityError,
)
from speechnexus_node_controller.domain.native_evidence import template_digest
from speechnexus_node_controller.domain.payloads import request_payload
from speechnexus_node_controller.domain.templates import (
    ApprovedRuntimeTemplate,
    ApprovedTemplateRegistry,
    EngineAuthKind,
    ReadinessKind,
    ReadinessRule,
    ReadOnlyBind,
    WarmupRequest,
)
from speechnexus_node_controller.infrastructure.engine_credentials import EngineCredentials
from speechnexus_node_controller.infrastructure.kubernetes_runtime import (
    CONFIG_DIGEST_ANNOTATION,
    GENERATION_LABEL,
    INSTANCE_ID_ANNOTATION,
    INSTANCE_ID_LABEL,
    POOL_ID_LABEL,
    TEMPLATE_ID_ANNOTATION,
    KubernetesNodeRuntime,
    KubernetesRuntimeSettings,
)
from speechnexus_node_controller.infrastructure.sqlite_intent_store import SqliteIntentStore

NODE_ID = "node-local-1"
POD_NAME = f"engine-{SAMPLE_INSTANCE_ID}-1"
KUBERNETES_NODE_NAME = "compute-1.example"


_Clock = FakeClock
_FakeCluster = FakeKubernetesCluster
_pod_from = pod_from_manifest


def _runtime(
    tmp_path: Path,
    cluster: _FakeCluster,
    *,
    credentials: EngineCredentials | None = None,
    clock: _Clock | None = None,
    checkpoints: InMemoryStopCheckpoints | None = None,
    **settings: Any,
) -> tuple[KubernetesNodeRuntime, _Clock]:
    resolved = _Clock() if clock is None else clock
    api = api_for(tmp_path, cluster)
    runtime = KubernetesNodeRuntime(
        api=api,
        node_id=NODE_ID,
        stop_checkpoints=checkpoints or InMemoryStopCheckpoints(),
        engine_credentials=credentials,
        settings=KubernetesRuntimeSettings(namespace=NAMESPACE, **settings),
        sleep=resolved.sleep,
        monotonic=resolved.monotonic,
    )
    return runtime, resolved


def test_prepare_creates_one_pod_for_the_generation_and_reports_ready(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    request = build_request()
    runtime, _clock = _runtime(tmp_path, cluster)

    observation = runtime.prepare(request, build_template())

    assert observation.observed_instance_state is ObservedInstanceState.READY
    assert observation.native_runtime_evidence is None
    assert len(cluster.created) == 1
    body = cluster.created[0]
    assert body["kind"] == "Pod"
    assert body["metadata"]["name"] == POD_NAME
    assert body["metadata"]["namespace"] == NAMESPACE
    assert body["metadata"]["labels"][INSTANCE_ID_LABEL] == SAMPLE_INSTANCE_ID
    assert body["metadata"]["labels"][GENERATION_LABEL] == "1"
    assert body["metadata"]["annotations"][INSTANCE_ID_ANNOTATION] == SAMPLE_INSTANCE_ID
    assert body["metadata"]["annotations"][TEMPLATE_ID_ANNOTATION] == request.approved_template_id
    assert body["metadata"]["annotations"][CONFIG_DIGEST_ANNOTATION] == request.config_digest
    container = body["spec"]["containers"][0]
    assert container["resources"] == {"limits": {"memory": str(GIB)}}
    assert body["spec"]["restartPolicy"] == "Never"
    assert "affinity" not in body["spec"]
    # The engine receives no API credential; only the controller has one.
    assert body["spec"]["automountServiceAccountToken"] is False
    # The Pod UID is the fencing anchor recorded the moment the API answered.
    assert runtime._pod_uids[(request.instance_id, request.instance_generation)] == POD_UID


@pytest.mark.parametrize(("millicores", "quantity"), [(400, "400m"), (1000, "1")])
def test_prepare_writes_the_approved_cpu_limit(
    tmp_path: Path, millicores: int, quantity: str
) -> None:
    cluster = _FakeCluster()
    runtime, _ = _runtime(tmp_path, cluster)
    template = replace(build_template(), initial_cpu_limit_millicores=millicores)

    observation = runtime.prepare(build_request(), template)

    assert observation.observed_instance_state is ObservedInstanceState.READY
    assert cluster.created[0]["spec"]["containers"][0]["resources"]["limits"]["cpu"] == quantity


@pytest.mark.parametrize("observed_cpu", [None, "500m"])
def test_prepare_refuses_readiness_if_the_approved_cpu_limit_drifted(
    tmp_path: Path, observed_cpu: str | None
) -> None:
    class ChangedLimitsCluster(_FakeCluster):
        def _advance(self, pod: dict[str, Any]) -> None:
            super()._advance(pod)
            (engine,) = pod["spec"]["containers"]
            limits = {"memory": str(GIB)}
            if observed_cpu is not None:
                limits["cpu"] = observed_cpu
            pod["spec"] = {
                **pod["spec"],
                "containers": [{**engine, "resources": {"limits": limits}}],
            }

    cluster = ChangedLimitsCluster()
    runtime, _ = _runtime(tmp_path, cluster)
    template = replace(build_template(), initial_cpu_limit_millicores=400)

    observed = runtime.prepare(build_request(), template)

    assert observed.observed_instance_state is ObservedInstanceState.QUARANTINED
    assert observed.quarantine_reason is not None and "CPU limit" in observed.quarantine_reason


class _PlacementCluster(_FakeCluster):
    physical_node: str | None = KUBERNETES_NODE_NAME

    def _advance(self, pod: dict[str, Any]) -> None:
        super()._advance(pod)
        spec = dict(pod["spec"])
        if self.physical_node is None:
            spec.pop("nodeName", None)
        else:
            spec["nodeName"] = self.physical_node
        pod["spec"] = spec


def test_prepare_pins_the_exact_kubernetes_node_without_bypassing_the_scheduler(
    tmp_path: Path,
) -> None:
    cluster = _PlacementCluster()
    runtime, _ = _runtime(tmp_path, cluster, kubernetes_node_name=KUBERNETES_NODE_NAME)
    request = build_request()

    observation = runtime.prepare(request, build_template())

    assert observation.observed_instance_state is ObservedInstanceState.READY
    spec = cluster.created[0]["spec"]
    assert "nodeName" not in spec
    affinity = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    node_match = {"key": "metadata.name", "operator": "In", "values": [KUBERNETES_NODE_NAME]}
    assert affinity == {"nodeSelectorTerms": [{"matchFields": [node_match]}]}


@pytest.mark.parametrize("physical_node", ["other-compute.example", None])
def test_prepare_and_stop_require_observed_kubernetes_placement(
    tmp_path: Path, physical_node: str | None
) -> None:
    cluster = _PlacementCluster()
    cluster.physical_node = physical_node
    checkpoints = InMemoryStopCheckpoints()
    runtime, _ = _runtime(
        tmp_path, cluster, checkpoints=checkpoints, kubernetes_node_name=KUBERNETES_NODE_NAME
    )
    request = build_request()
    stop = replace(request, intent_id="intent-stop", action=RuntimeActionKind.STOP, fencing_token=2)
    template = build_template()

    if physical_node is None:
        with pytest.raises(RuntimeControllerUnavailableError, match="Kubernetes node"):
            runtime.prepare(request, template)
    else:
        observed = runtime.prepare(request, template)
        assert observed.observed_instance_state is ObservedInstanceState.QUARANTINED
        assert observed.native_runtime_evidence is None

    assert cluster.pods[POD_NAME]["status"]["phase"] == "Running"
    failure = IntentConflictError if physical_node else RuntimeControllerUnavailableError
    with pytest.raises(failure, match="Kubernetes node"):
        runtime.stop(stop, template)
    assert cluster.deletes == []
    assert checkpoints.get_stop_checkpoint(stop) is None


def test_unscheduled_pending_pod_keeps_loading(tmp_path: Path) -> None:
    cluster = _PlacementCluster()
    cluster.physical_node = None
    cluster.ready_after_gets = None
    runtime, _ = _runtime(
        tmp_path, cluster, kubernetes_node_name=KUBERNETES_NODE_NAME, pod_ready_timeout_seconds=2.0
    )

    observation = runtime.prepare(build_request(), build_template())

    assert observation.observed_instance_state is ObservedInstanceState.LOADING
    assert observation.error_code is RuntimeIntentErrorCode.WARMUP_DEADLINE_EXCEEDED


def test_stop_does_not_capture_exit_from_a_pod_on_another_node_after_delete(
    tmp_path: Path,
) -> None:
    class DriftedCluster(_PlacementCluster):
        def _mark_terminating(self, pod: dict[str, Any]) -> None:
            super()._mark_terminating(pod)
            pod["spec"]["nodeName"] = "other-compute.example"

    cluster = DriftedCluster()
    cluster.exit_code_on_delete = 0
    checkpoints = InMemoryStopCheckpoints()
    runtime, _ = _runtime(
        tmp_path, cluster, checkpoints=checkpoints, kubernetes_node_name=KUBERNETES_NODE_NAME
    )
    request = build_request()
    stop = replace(request, intent_id="intent-stop", action=RuntimeActionKind.STOP, fencing_token=2)
    template = build_template()
    assert runtime.prepare(request, template).observed_instance_state is ObservedInstanceState.READY

    with pytest.raises(IntentConflictError, match="Kubernetes node"):
        runtime.stop(stop, template)

    assert len(cluster.deletes) == 1
    checkpoint = checkpoints.get_stop_checkpoint(stop)
    assert checkpoint is not None and checkpoint.stage == "deletion_requested"


def test_prepare_waits_for_the_pod_ready_condition_before_reporting_ready(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    cluster.ready_after_gets = 3
    runtime, clock = _runtime(tmp_path, cluster)

    observation = runtime.prepare(build_request(), build_template())

    assert observation.observed_instance_state is ObservedInstanceState.READY
    # One existence lookup plus two Pending polls before the Ready condition
    # appeared. Returning ready without waiting would leave both counters at zero.
    assert cluster.gets == 3
    assert len(clock.sleeps) == 2


def test_prepare_reports_loading_and_a_reason_when_the_budget_expires(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    cluster.ready_after_gets = None
    runtime, _clock = _runtime(
        tmp_path,
        cluster,
        pod_ready_timeout_seconds=2.5,
        poll_interval_seconds=1.0,
    )

    observation = runtime.prepare(build_request(), build_template())

    assert observation.observed_instance_state is ObservedInstanceState.LOADING
    assert observation.error_code is RuntimeIntentErrorCode.WARMUP_DEADLINE_EXCEEDED


def test_prepare_never_reports_ready_when_the_api_refuses_creation(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    cluster.create_status = 422
    runtime, _clock = _runtime(tmp_path, cluster)

    observed: Any = None
    with contextlib.suppress(RuntimeControllerUnavailableError):
        observed = runtime.prepare(build_request(), build_template())
    assert observed is None, f"a refused create was observed as {observed}"

    assert len(cluster.created) == 1
    # Only the pre-create existence lookup happened; a refused create is never
    # observed as a Pod and never reported ready.
    assert cluster.gets == 1


def test_prepare_refuses_a_template_that_declares_a_dedicated_network(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    runtime, _clock = _runtime(tmp_path, cluster)

    observation = runtime.prepare(
        build_request(), build_template(network_name="synthetic-internal-network")
    )

    # Nothing was created and no API call was made: the driver refuses the
    # template instead of silently widening the isolation it declares.
    assert cluster.created == []
    assert cluster.requests == []
    assert observation.observed_instance_state is ObservedInstanceState.FAILED
    assert observation.error_code is RuntimeIntentErrorCode.INSTANCE_PREPARE_FAILED
    assert observation.quarantine_reason is not None
    assert "unsupported" in observation.quarantine_reason
    assert "network_name" in observation.quarantine_reason


def test_prepare_refuses_a_gpu_template_this_deployment_never_bounded(
    tmp_path: Path,
) -> None:
    """No Pod is created for a VRAM bound the deployment cannot state (#1262).

    Creating it anyway is what shipped: the engine's own default took 92% of the
    card, so the failure surfaced at engine start-up on a shared card and nowhere
    on a dedicated one.
    """
    cluster = _FakeCluster()
    runtime, _clock = _runtime(tmp_path, cluster)

    observation = runtime.prepare(build_request(), build_template(gpu_device_count=1))

    assert cluster.created == []
    assert cluster.requests == []
    assert observation.observed_instance_state is ObservedInstanceState.FAILED
    assert observation.error_code is RuntimeIntentErrorCode.GPU_BUDGET_UNDECLARED
    assert "SPEECHNEXUS_CONTROLLER_ENGINE_GPU_MEMORY_UTILIZATION" in (
        observation.quarantine_reason or ""
    )


def test_prepare_derives_the_engine_bound_from_the_two_declared_numbers(
    tmp_path: Path,
) -> None:
    """A budget plus the card's size is enough to state the bound without a ratio."""
    cluster = _FakeCluster()
    runtime, _clock = _runtime(tmp_path, cluster, gpu_memory_mib=12316, gpu_total_mib=124577)

    runtime.prepare(build_request(), build_template(gpu_device_count=1, command=("--model", "m")))

    container = cluster.created[0]["spec"]["containers"][0]
    assert container["args"][-2:] == ["--gpu-memory-utilization", "0.0988"]


def test_prepare_runs_the_approved_reference_and_proves_it_by_digest(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    runtime, _clock = _runtime(tmp_path, cluster)

    runtime.prepare(build_request(), build_template())

    # The reference is the approved one, exactly as docker_runtime passes it: a
    # digest reference names a different image to the runtime, so a locally built
    # image that only exists in the node's store can never be resolved by it.
    container = cluster.created[0]["spec"]["containers"][0]
    assert container["image"] == SAMPLE_IMAGE_REFERENCE


def test_prepare_never_reports_ready_for_an_image_that_is_not_the_approved_one(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    # A pod that started some other build: the tag was repointed, the node had a
    # stale layer, or the image was replaced under the same name.
    cluster.running_image_id = "docker.io/local/synthetic-engine@sha256:" + "d" * 64
    runtime, _clock = _runtime(tmp_path, cluster)

    observation = runtime.prepare(build_request(), build_template())

    assert observation.observed_instance_state is ObservedInstanceState.QUARANTINED
    assert IMAGE_DIGEST in (observation.quarantine_reason or "")


def test_prepare_uses_the_gpu_through_the_runtime_class_never_as_a_resource(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    runtime, _clock = _runtime(tmp_path, cluster, gpu_memory_mib=6144, gpu_total_mib=24576)

    runtime.prepare(build_request(), build_template(gpu_device_count=1))

    body = cluster.created[0]
    container = body["spec"]["containers"][0]
    assert body["spec"]["runtimeClassName"] == "nvidia"
    environment = {entry["name"]: entry["value"] for entry in container["env"]}
    assert environment["NVIDIA_VISIBLE_DEVICES"] == "all"
    assert environment["NVIDIA_DRIVER_CAPABILITIES"] == "compute,utility"
    # This cluster exposes the GPU through the RuntimeClass handler, not a device
    # plugin: a nvidia.com/gpu request would leave the Pod Pending forever.
    assert "requests" not in container["resources"]
    assert "nvidia.com/gpu" not in json.dumps(body)


def test_prepare_carries_the_approved_argv_binds_and_transport_probe(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    runtime, _clock = _runtime(tmp_path, cluster)

    runtime.prepare(
        build_request(),
        build_template(
            command=("/usr/bin/engine", "--model", "/models/asr", "--port", "9000"),
            readiness=ReadinessRule(kind=ReadinessKind.HTTP_STATUS_OK, port=9000, path="/health"),
            read_only_binds=(ReadOnlyBind(source="/models/asr", target="/models/asr"),),
        ),
    )

    body = cluster.created[0]
    container = body["spec"]["containers"][0]
    # A read-only bind names its volume; it must never rename the Pod.  The Pod
    # name is the instance identity the driver later looks itself up by, so a
    # bind that rebinds it makes every instance collide on one name.
    assert body["metadata"]["name"] == POD_NAME
    assert body["spec"]["volumes"][0]["name"] == "approved-bind-0"
    # The template argv replaces the image CMD, never its ENTRYPOINT: Docker
    # passes it as ``Cmd`` and k8s spells that ``args``.  ``command`` must stay
    # absent so the image entrypoint still runs -- the deployed ASR template
    # starts at ``--model`` precisely because ``vllm serve`` is its entrypoint.
    assert "command" not in container
    assert container["args"] == ["/usr/bin/engine", "--model", "/models/asr", "--port", "9000"]
    assert container["readinessProbe"]["httpGet"] == {"path": "/health", "port": 9000}
    volume = body["spec"]["volumes"][0]
    assert volume["hostPath"] == {"path": "/models/asr", "type": "Directory"}
    mount = container["volumeMounts"][0]
    assert mount["mountPath"] == "/models/asr"
    assert mount["readOnly"] is True


def test_prepare_reuses_its_own_pod_instead_of_creating_a_second_one(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    request = build_request()
    runtime, _clock = _runtime(tmp_path, cluster)
    first = runtime.prepare(request, build_template())

    second = runtime.prepare(request, build_template())

    assert len(cluster.created) == 1
    assert second.observed_instance_state is ObservedInstanceState.READY
    assert first.observed_instance_state is second.observed_instance_state


def test_prepare_never_adopts_a_same_named_pod_with_another_identity(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    request = build_request()
    template = build_template()
    # A Pod of this name exists, but it belongs to another configuration digest:
    # adopting it would report this generation prepared on someone else's Pod.
    cluster.pods[POD_NAME] = _pod_from(
        {
            "metadata": {
                "name": POD_NAME,
                "namespace": NAMESPACE,
                "labels": {INSTANCE_ID_LABEL: SAMPLE_INSTANCE_ID},
                "annotations": {
                    INSTANCE_ID_ANNOTATION: SAMPLE_INSTANCE_ID,
                    TEMPLATE_ID_ANNOTATION: request.approved_template_id,
                    CONFIG_DIGEST_ANNOTATION: "sha256:" + "e" * 64,
                },
            },
            "spec": {},
        }
    )
    runtime, _clock = _runtime(tmp_path, cluster)

    with pytest.raises(IntentConflictError):
        runtime.prepare(request, template)

    assert cluster.created == []


def test_prepare_reports_a_terminated_pod_as_failed(tmp_path: Path) -> None:
    cluster = _FakeCluster()
    cluster.terminal_phase = "Failed"
    cluster.terminal_exit_code = 1
    runtime, _clock = _runtime(tmp_path, cluster)

    observation = runtime.prepare(build_request(), build_template())

    assert observation.observed_instance_state is ObservedInstanceState.FAILED
    assert observation.error_code is RuntimeIntentErrorCode.INSTANCE_PREPARE_FAILED


def test_prepare_quarantines_a_pod_replaced_by_another_identity(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    cluster.ready_after_gets = None
    cluster.replacement_uid = "pod-uid-2"
    runtime, _clock = _runtime(
        tmp_path, cluster, pod_ready_timeout_seconds=30.0, poll_interval_seconds=1.0
    )

    observation = runtime.prepare(build_request(), build_template())

    assert observation.observed_instance_state is ObservedInstanceState.QUARANTINED
    assert observation.quarantine_reason is not None


def test_a_pod_ready_observation_is_not_instance_readiness_for_warmup(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    runtime, _clock = _runtime(tmp_path, cluster)
    warmup = WarmupRequest(
        path="/v1/audio/transcriptions",
        content_type="audio/wav",
        body_path=str(_warmup_body(tmp_path)),
        body_sha256=_warmup_digest(),
        timeout_seconds=30.0,
    )

    observation = runtime.prepare(
        build_request(),
        build_template(
            command=("/usr/bin/engine", "--port", "9000"),
            readiness=ReadinessRule(kind=ReadinessKind.HTTP_WARMUP_OK, port=9000, warmup=warmup),
        ),
    )

    # This fake reports Pod Ready without an engine container ID, which cannot
    # prove that a response belongs to the observed engine.
    assert cluster.gets == 2
    assert observation.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert observation.error_code is None


def test_prepare_supplies_the_per_generation_native_credential(
    tmp_path: Path,
) -> None:
    cluster = _FakeCluster()
    credentials = EngineCredentials("a" * 64)
    runtime, _clock = _runtime(tmp_path, cluster, credentials=credentials)
    request = build_request()
    template = build_template(
        command=("/usr/bin/engine", "--port", "9000"),
        engine_auth=EngineAuthKind.VLLM_API_KEY_V1,
        readiness=ReadinessRule(
            kind=ReadinessKind.HTTP_WARMUP_OK,
            port=9000,
            warmup=WarmupRequest(
                path="/v1/audio/transcriptions",
                content_type="audio/wav",
                body_path=str(_warmup_body(tmp_path)),
                body_sha256=_warmup_digest(),
                timeout_seconds=30.0,
            ),
        ),
    )

    runtime.prepare(request, template)

    container = cluster.created[0]["spec"]["containers"][0]
    environment = {entry["name"]: entry["value"] for entry in container["env"]}
    assert environment["VLLM_API_KEY"] == credentials.for_instance(request)


_WARMUP_BODY = b"synthetic-warmup-body"
_NATIVE_WARMUP_BODY = b'{ "model": "synthetic-tts", "input": "warmup" }\n'
_NATIVE_WARMUP_PATH = "/v1/audio/speech"
_MODEL_DIRECTORY = b'{"object":"list","data":[{"object":"model","id":"synthetic-tts"}]}'
_SYNTHETIC_CREDENTIALS = EngineCredentials("a" * 64)


class _WarmupCluster(_FakeCluster):
    """Point the Pod's running engine at a loopback server."""

    engine_container_id = "containerd://warmup-engine-1"
    engine_started_at = "2026-12-02T02:00:00Z"
    engine_address = "127.0.0.1"
    physical_node: str | None = None

    def _advance(self, pod: dict[str, Any]) -> None:
        super()._advance(pod)
        status = pod["status"]
        if status["phase"] == "Running":
            if self.physical_node is not None:
                pod["spec"] = {**pod["spec"], "nodeName": self.physical_node}
            status["podIP"] = self.engine_address
            engine = status["containerStatuses"][0]
            engine["containerID"] = self.engine_container_id
            running = engine["state"].get("running")
            if isinstance(running, dict):
                running["startedAt"] = self.engine_started_at


class _WarmupEngine:
    port: int

    def __init__(self) -> None:
        self.requests: list[tuple[str, str | None, str | None, bytes]] = []
        self.model_reads: list[tuple[str, str | None]] = []
        self.retirement_reply: Callable[[str, str | None], tuple[int, bytes]] = (
            lambda _path, _authorization: (404, b"{}")
        )
        self.reply: Callable[[], int] = lambda: 200
        self.model_reply: Callable[[], tuple[int, bytes]] = lambda: (200, _MODEL_DIRECTORY)
        self.truncate_response = False


@pytest.fixture
def warmup_engine() -> Iterator[_WarmupEngine]:
    engine = _WarmupEngine()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            authorization = self.headers.get("Authorization")
            retirement = self.path.startswith("/v1/nexus/realtime-tts/units/")
            if retirement:
                status, response = engine.retirement_reply(self.path, authorization)
            else:
                engine.model_reads.append((self.path, authorization))
                status, response = engine.model_reply()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            if retirement:
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(response)

        def do_POST(self) -> None:
            engine.requests.append(
                (
                    self.path,
                    self.headers.get("Authorization"),
                    self.headers.get("Content-Type"),
                    self.rfile.read(int(self.headers["Content-Length"])),
                )
            )
            self.send_response(engine.reply())
            response = b"synthetic audio"
            self.send_header("Content-Length", str(len(response) + int(engine.truncate_response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, _format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        engine.port = server.server_port
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield engine
        finally:
            server.shutdown()
            thread.join(timeout=2)


def _native_warmup_template(
    tmp_path: Path,
    engine: _WarmupEngine,
    *,
    body_sha256: str | None = None,
    timeout_seconds: float = 30.0,
) -> ApprovedRuntimeTemplate:
    body = tmp_path / "native-warmup.json"
    body.write_bytes(_NATIVE_WARMUP_BODY)
    digest = "sha256:" + hashlib.sha256(_NATIVE_WARMUP_BODY).hexdigest()
    return build_template(
        command=("/usr/bin/engine", "--port", str(engine.port)),
        pools=frozenset({"tts-batch", "asr-batch"}),
        variant_slot="synthetic-tts",
        engine_auth=EngineAuthKind.VLLM_API_KEY_V1,
        readiness=ReadinessRule(
            kind=ReadinessKind.HTTP_WARMUP_OK,
            port=engine.port,
            warmup=WarmupRequest(
                path=_NATIVE_WARMUP_PATH,
                content_type="application/json",
                body_path=str(body),
                body_sha256=body_sha256 or digest,
                attempts=2,
                timeout_seconds=timeout_seconds,
            ),
        ),
    )


@pytest.mark.parametrize(
    "fault",
    (
        None,
        "approval_absent",
        "wrong_uid",
        "wrong_request",
        "wrong_template",
        "memory_overflow",
        "cpu_overflow",
        "limits_pending",
        "wrong_live_process",
    ),
)
def test_variant_handoff_checks_the_resident_pod_and_exact_intent(
    tmp_path: Path,
    warmup_engine: _WarmupEngine,
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
) -> None:
    mib = 1024**2
    uid = "6b4f662f-1eb1-4aff-88a9-7250a799a6d0"
    monkeypatch.setattr("tests.fake.kubernetes_cluster.POD_UID", uid)
    cluster = _WarmupCluster()
    runtime, _ = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    original = _native_warmup_template(tmp_path, warmup_engine)
    successor = replace(
        original,
        template_id="template-vivian-shared",
        initial_cpu_limit_millicores=400,
        container_memory_limit_bytes=5840 * mib,
        allowed_pool_ids=frozenset({"tts-realtime"}),
    )
    first = build_request(intent_id="prepare-original", pool_id="tts-batch")
    second = build_request(
        intent_id="prepare-successor",
        pool_id="tts-realtime",
        instance_id="instance-vivian-shared",
        approved_template_id=successor.template_id,
        reserved_memory=build_reservation(
            peak=RuntimeMemoryVector(unified_memory_bytes=5840 * mib),
        ),
    )
    planned = replace(second, fencing_token=2) if fault == "wrong_request" else second
    approval_path = tmp_path / "variant-handoff.json"
    approval_path.write_text(
        json.dumps(
            {
                "predecessor_prepare_intent_id": first.intent_id,
                "predecessor_pod_uid": (
                    "6b4f662f-1eb1-4aff-88a9-7250a799a6d1" if fault == "wrong_uid" else uid
                ),
                "predecessor_memory_mib": 6400,
                "predecessor_cpu_m": 1500,
                "node_memory_mib": 12239 if fault == "memory_overflow" else 12288,
                "node_cpu_m": 1899 if fault == "cpu_overflow" else 2000,
                "successor_template_digest": template_digest(
                    original if fault == "wrong_template" else successor
                ),
                "successor": request_payload(planned),
            }
        )
    )
    approval = None if fault == "approval_absent" else load_variant_handoff(approval_path)
    with contextlib.closing(SqliteIntentStore(tmp_path / "intents.sqlite3")) as store:
        service = NodeRuntimeControlService(
            node_id=NODE_ID,
            templates=ApprovedTemplateRegistry((original, successor)),
            store=store,
            runtime=runtime,
            variant_handoff=approval,
            observe_handoff_limits=runtime.verify_handoff_limits,
        )
        service.submit_intent(first)
        service.reconcile_instance(first.instance_id, first.instance_generation)
        observed = store.get(first.intent_id)
        assert observed is not None and observed.intent_state is RuntimeIntentState.SUCCEEDED
        pod = cluster.pods[POD_NAME]
        limits = {"cpu": "1500m", "memory": "6400Mi"}
        pod["spec"]["containers"][0]["resources"]["limits"] = limits
        applied = {**limits, "memory": "12Gi"} if fault == "limits_pending" else limits
        pod["status"]["containerStatuses"][0]["resources"] = {"limits": applied}
        if fault == "wrong_live_process":
            cluster.engine_container_id = "containerd://replacement-container"
        if fault is not None:
            with pytest.raises(VariantExclusivityError):
                service.submit_intent(second)
            assert store.get(second.intent_id) is None
            assert len(cluster.created) == 1
            return

        service.submit_intent(second)
        assert store.get(second.intent_id) is not None
        assert service.submit_intent(second).idempotent_replay
        with pytest.raises(VariantExclusivityError):
            service.submit_intent(
                replace(second, intent_id="prepare-third", instance_id="instance-third")
            )
        assert len(cluster.created) == 2 and not cluster.deletes


def test_prepare_requires_two_authenticated_native_warmup_responses(
    tmp_path: Path, warmup_engine: _WarmupEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _WarmupCluster()
    runtime, _clock = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    request = build_request(pool_id="tts-batch", instance_id="instance-tts-test")
    template = _native_warmup_template(tmp_path, warmup_engine)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")

    expected_post = (
        _NATIVE_WARMUP_PATH,
        f"Bearer {_SYNTHETIC_CREDENTIALS.for_instance(request)}",
        "application/json",
        _NATIVE_WARMUP_BODY,
    )
    partial = runtime.prepare(request, template)

    descriptor = tmp_path / "gateway-file-tts-endpoint.json"
    descriptor.write_text(
        json.dumps(
            {
                "protocol": "vllm_api_key_v1",
                "port": warmup_engine.port,
                "target": {
                    "host_node_id": request.target_node_id,
                    "pool_id": request.pool_id,
                    "instance_id": request.instance_id,
                    "instance_generation": request.instance_generation,
                },
            }
        )
    )
    renderer = Path(__file__).resolve().parents[3] / "deploy/cluster/render-gateway-endpoint.py"
    service_arguments = ["--kind", "tts", "--service-manifest", "--file", str(descriptor)]
    rendered = subprocess.run(
        [sys.executable, str(renderer), *service_arguments],
        capture_output=True,
        text=True,
        check=True,
    )
    selector = json.loads(rendered.stdout)["spec"]["selector"]
    labels = dict(cluster.created[0]["metadata"]["labels"])
    assert all(labels.get(key) == value for key, value in selector.items())
    labels[GENERATION_LABEL] = str(request.instance_generation + 1)
    assert not all(labels.get(key) == value for key, value in selector.items())

    assert warmup_engine.requests == [expected_post]
    assert partial.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert partial.native_runtime_evidence is None
    assert partial.native_runtime_identity is None

    live = runtime.native_identity(request, template)
    assert live is not None
    assert (live.sandbox_id, live.container_id, live.started_at) == (
        POD_UID,
        cluster.engine_container_id,
        cluster.engine_started_at,
    )
    assert warmup_engine.requests == [expected_post]

    observation = runtime.inspect(request, template)

    assert warmup_engine.requests == [expected_post, expected_post]
    assert observation is not None
    assert observation.observed_instance_state is ObservedInstanceState.READY
    evidence = observation.native_runtime_evidence
    assert evidence is not None
    assert evidence.native_auth_kind == EngineAuthKind.VLLM_API_KEY_V1.value
    assert evidence.image_digest == IMAGE_DIGEST
    assert observation.native_runtime_identity == live

    confirmed = runtime.inspect(request, template)

    assert confirmed is not None
    assert confirmed.observed_instance_state is ObservedInstanceState.READY
    assert confirmed.native_runtime_evidence == evidence
    assert confirmed.native_runtime_identity == live
    assert warmup_engine.requests == [expected_post, expected_post]


def test_native_identity_reads_the_live_pod_without_adopting_or_warming_it(
    tmp_path: Path, warmup_engine: _WarmupEngine
) -> None:
    cluster = _WarmupCluster()
    request = build_request()
    template = _native_warmup_template(tmp_path, warmup_engine)
    runtime, _ = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    runtime.prepare(request, template)
    ready = runtime.inspect(request, template)
    assert ready is not None
    original = ready.native_runtime_identity
    assert original is not None

    restarted, _ = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    assert restarted.native_identity(request, template) == original
    assert restarted._pod_uids == {}
    assert restarted._prepare_actions == {}

    cluster.replacement_uid = REPLACEMENT_POD_UID
    replacement = restarted.native_identity(request, template)
    assert replacement is not None
    assert replacement.sandbox_id == REPLACEMENT_POD_UID
    assert replacement != original
    assert restarted._pod_uids == {}

    pod = next(iter(cluster.pods.values()))
    pod["metadata"]["deletionTimestamp"] = "2026-12-02T02:01:00Z"
    assert restarted.native_identity(request, template) is None
    del pod["metadata"]["deletionTimestamp"]
    for variable in pod["spec"]["containers"][0]["env"]:
        if variable["name"] == "VLLM_API_KEY":
            variable["value"] = "0" * 64
    assert restarted.native_identity(request, template) is None

    cluster.pod_read_status = 403
    with pytest.raises(RuntimeControllerUnavailableError, match="native identity"):
        restarted.native_identity(request, template)
    cluster.pod_read_status = 200
    cluster.pods.clear()
    assert restarted.native_identity(request, template) is None
    assert cluster.deletes == []
    assert len(cluster.created) == 1
    assert len(warmup_engine.requests) == 2
    assert warmup_engine.model_reads == []


@pytest.mark.parametrize("amended_cpu", [None, "1300m"])
def test_native_continuity_rereads_the_pod_around_an_authenticated_model_lookup(
    tmp_path: Path,
    warmup_engine: _WarmupEngine,
    monkeypatch: pytest.MonkeyPatch,
    amended_cpu: str | None,
) -> None:
    cluster = _WarmupCluster()
    request = build_request()
    template = replace(
        _native_warmup_template(tmp_path, warmup_engine), initial_cpu_limit_millicores=400
    )
    runtime, _ = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    runtime.prepare(request, template)
    ready = runtime.inspect(request, template)
    assert ready is not None
    original = ready.native_runtime_identity
    assert original is not None

    if amended_cpu is not None:
        pod = next(iter(cluster.pods.values()))
        pod["spec"]["containers"][0]["resources"]["limits"]["cpu"] = amended_cpu

    restarted, _ = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    mismatch = replace(original, container_id="containerd://a-different-engine")
    assert restarted.probe_native_continuity(request, template, mismatch) is None
    assert warmup_engine.model_reads == []

    initial_reads = cluster.gets

    def checked_models() -> tuple[int, bytes]:
        assert cluster.gets == initial_reads + 1
        return 200, _MODEL_DIRECTORY

    warmup_engine.model_reply = checked_models
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    assert restarted.probe_native_continuity(request, template, original) == "synthetic-tts"
    assert cluster.gets == initial_reads + 2
    assert warmup_engine.model_reads == [
        ("/v1/models", f"Bearer {_SYNTHETIC_CREDENTIALS.for_instance(request)}")
    ]
    assert len(warmup_engine.requests) == 2
    assert restarted._prepare_actions == {}
    assert restarted._pod_uids == {}


@pytest.mark.parametrize(
    "fault",
    [
        "auth_rejected",
        "empty_models",
        "wrong_model",
        "pod_replaced",
        "container_replaced",
        "pod_address_changed",
        "pod_node_changed",
        "pool_relabelled",
        "api_unavailable",
        "pod_missing",
        "late_response",
    ],
)
def test_ready_pod_with_failed_native_continuity_is_refused(
    tmp_path: Path, warmup_engine: _WarmupEngine, fault: str
) -> None:
    cluster = _WarmupCluster()
    cluster.physical_node = KUBERNETES_NODE_NAME
    request = build_request()
    template = _native_warmup_template(tmp_path, warmup_engine)
    runtime, clock = _runtime(
        tmp_path,
        cluster,
        credentials=_SYNTHETIC_CREDENTIALS,
        kubernetes_node_name=KUBERNETES_NODE_NAME,
    )
    runtime.prepare(request, template)
    ready = runtime.inspect(request, template)
    assert ready is not None
    original = ready.native_runtime_identity
    assert original is not None

    def models_with_fault() -> tuple[int, bytes]:
        match fault:
            case "auth_rejected":
                return 401, _MODEL_DIRECTORY
            case "empty_models":
                return 200, b'{"object":"list","data":[]}'
            case "wrong_model":
                return 200, _MODEL_DIRECTORY.replace(b"synthetic-tts", b"other-model")
            case "pod_replaced":
                cluster.replacement_uid = REPLACEMENT_POD_UID
            case "container_replaced":
                cluster.engine_container_id = "containerd://warmup-engine-2"
            case "pod_address_changed":
                cluster.engine_address = "127.0.0.2"
            case "pod_node_changed":
                cluster.physical_node = "other-compute.example"
            case "pool_relabelled":
                next(iter(cluster.pods.values()))["metadata"]["labels"][POOL_ID_LABEL] = (
                    "other-pool"
                )
            case "api_unavailable":
                cluster.pod_read_status = 403
            case "pod_missing":
                cluster.pods.clear()
            case "late_response":
                clock.now += 6
        return 200, _MODEL_DIRECTORY

    warmup_engine.model_reply = models_with_fault
    assert runtime.probe_native_continuity(request, template, original) is None
    assert len(warmup_engine.model_reads) == 1
    assert len(warmup_engine.requests) == 2


@pytest.mark.parametrize("rejected_status,truncated", [(401, False), (200, True)])
def test_prepare_needs_two_completed_successful_warmup_responses(
    tmp_path: Path,
    warmup_engine: _WarmupEngine,
    rejected_status: int,
    truncated: bool,
) -> None:
    cluster = _WarmupCluster()
    runtime, _clock = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    request = build_request()
    template = _native_warmup_template(tmp_path, warmup_engine)
    partial = runtime.prepare(request, template)
    assert partial.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert len(warmup_engine.requests) == 1

    warmup_engine.reply = lambda: rejected_status
    warmup_engine.truncate_response = truncated
    rejected = runtime.inspect(request, template)

    assert len(warmup_engine.requests) == 2
    assert rejected is not None
    assert rejected.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert rejected.native_runtime_evidence is None


def test_prepare_sends_no_warmup_request_when_the_body_digest_differs(
    tmp_path: Path, warmup_engine: _WarmupEngine
) -> None:
    cluster = _WarmupCluster()
    runtime, _clock = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    template = _native_warmup_template(tmp_path, warmup_engine, body_sha256="sha256:" + "0" * 64)

    observation = runtime.prepare(build_request(), template)

    assert warmup_engine.requests == []
    assert observation.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert observation.native_runtime_evidence is None


@pytest.mark.parametrize("drift", ["credential", "args"])
def test_prepare_quarantines_a_ready_pod_with_an_unapproved_engine_launch(
    tmp_path: Path, warmup_engine: _WarmupEngine, drift: str
) -> None:
    class DriftedCluster(_WarmupCluster):
        def _advance(self, pod: dict[str, Any]) -> None:
            super()._advance(pod)
            engine = next(item for item in pod["spec"]["containers"] if item["name"] == "engine")
            if drift == "credential":
                engine["env"] = [
                    entry for entry in engine["env"] if entry["name"] != "VLLM_API_KEY"
                ]
            else:
                engine["args"] = [*engine["args"][:1], "--api-key=synthetic-override"]

    cluster = DriftedCluster()
    runtime, _clock = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    template = _native_warmup_template(tmp_path, warmup_engine)

    observation = runtime.prepare(build_request(), template)

    assert cluster.pods[POD_NAME]["status"]["conditions"] == [{"type": "Ready", "status": "True"}]
    assert warmup_engine.requests == []
    assert observation.observed_instance_state is ObservedInstanceState.QUARANTINED
    assert observation.native_runtime_evidence is None


@pytest.mark.parametrize("replaced", ["pod_uid", "engine_container_id", "started_at"])
def test_warmup_discards_the_final_response_when_the_running_identity_changes(
    tmp_path: Path, warmup_engine: _WarmupEngine, replaced: str
) -> None:
    cluster = _WarmupCluster()
    runtime, _clock = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    request = build_request()
    template = _native_warmup_template(tmp_path, warmup_engine)
    partial = runtime.prepare(request, template)
    assert partial.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert len(warmup_engine.requests) == 1

    def replace_running_identity() -> int:
        if replaced == "pod_uid":
            cluster.replacement_uid = REPLACEMENT_POD_UID
        elif replaced == "engine_container_id":
            cluster.engine_container_id = "containerd://warmup-engine-2"
        else:
            cluster.engine_started_at = "2026-12-02T02:01:00Z"
        return 200

    warmup_engine.reply = replace_running_identity
    observation = runtime.inspect(request, template)

    assert len(warmup_engine.requests) == 2
    assert observation is not None
    assert observation.observed_instance_state is not ObservedInstanceState.READY
    assert observation.native_runtime_evidence is None
    assert observation.native_runtime_identity is None


def test_a_warmup_response_that_finishes_after_the_deadline_cannot_grant_readiness(
    tmp_path: Path, warmup_engine: _WarmupEngine
) -> None:
    cluster = _WarmupCluster()
    runtime, clock = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    request = build_request()
    timeout_seconds = 5.0
    template = _native_warmup_template(tmp_path, warmup_engine, timeout_seconds=timeout_seconds)
    partial = runtime.prepare(request, template)
    assert partial.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert len(warmup_engine.requests) == 1

    def finish_after_deadline() -> int:
        clock.now += timeout_seconds + 1
        return 200

    warmup_engine.reply = finish_after_deadline
    observation = runtime.inspect(request, template)

    assert len(warmup_engine.requests) == 2
    assert observation is not None
    assert observation.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert observation.error_code is RuntimeIntentErrorCode.WARMUP_DEADLINE_EXCEEDED
    assert observation.native_runtime_evidence is None

    retried = runtime.prepare(request, template)

    assert len(warmup_engine.requests) == 2
    assert retried.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert retried.error_code is RuntimeIntentErrorCode.WARMUP_DEADLINE_EXCEEDED


@pytest.mark.parametrize("resumed", [False, True])
def test_restarted_inspect_cannot_send_warmup_or_reuse_unobserved_progress(
    tmp_path: Path, warmup_engine: _WarmupEngine, resumed: bool
) -> None:
    cluster = _WarmupCluster()
    previous, _clock = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    request = build_request()
    template = _native_warmup_template(tmp_path, warmup_engine)
    assert previous.prepare(request, template).observed_instance_state is (
        ObservedInstanceState.WARMING_UP
    )
    ready = previous.inspect(request, template)
    assert ready is not None
    assert ready.observed_instance_state is ObservedInstanceState.READY
    assert len(warmup_engine.requests) == 2

    restarted, _clock = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    observation = restarted.inspect(request, template, resumed=resumed)

    assert len(warmup_engine.requests) == 2
    assert observation is not None
    assert observation.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert observation.error_code is None
    assert observation.native_runtime_evidence is None


def test_pending_tts_intent_persists_warmup_readiness_and_replays_evidence_after_restart(
    tmp_path: Path, warmup_engine: _WarmupEngine
) -> None:
    cluster = _WarmupCluster()
    runtime, _clock = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    request = build_request(pool_id="tts-batch")
    templates = ApprovedTemplateRegistry((_native_warmup_template(tmp_path, warmup_engine),))
    path = tmp_path / "intents.sqlite3"
    with contextlib.closing(SqliteIntentStore(path)) as store:
        service = NodeRuntimeControlService(
            node_id=NODE_ID, templates=templates, store=store, runtime=runtime
        )
        service.submit_intent(request)

        warming = store.get(request.intent_id)
        assert warming is not None
        assert warming.intent_state is RuntimeIntentState.RECONCILING
        assert warming.observed_instance_state is ObservedInstanceState.WARMING_UP
        assert warming.memory_hold is MemoryHold.PEAK
        assert warming.native_runtime_evidence is None
        assert warming.native_runtime_identity is None
        assert len(warmup_engine.requests) == 1

        report = service.observe_pending()

        assert report.updated == 1
        assert report.failed == 0
        ready = store.get(request.intent_id)
        assert ready is not None
        assert ready.intent_state is RuntimeIntentState.SUCCEEDED
        assert ready.observed_instance_state is ObservedInstanceState.READY
        assert ready.memory_hold is MemoryHold.STEADY
        evidence = ready.native_runtime_evidence
        assert evidence is not None
        assert evidence.native_auth_kind == EngineAuthKind.VLLM_API_KEY_V1.value
        assert evidence.image_digest == IMAGE_DIGEST
        identity = ready.native_runtime_identity
        assert identity is not None
        assert (identity.sandbox_id, identity.container_id, identity.started_at) == (
            POD_UID,
            cluster.engine_container_id,
            cluster.engine_started_at,
        )
        assert len(warmup_engine.requests) == 2

    previous_kubernetes_requests = len(cluster.requests)
    restarted, _clock = _runtime(tmp_path, cluster, credentials=_SYNTHETIC_CREDENTIALS)
    with contextlib.closing(SqliteIntentStore(path)) as reopened:
        service = NodeRuntimeControlService(
            node_id=NODE_ID, templates=templates, store=reopened, runtime=restarted
        )

        assert service.get_intent(request.intent_id) == ready
        replay = service.submit_intent(request)
        assert replay.idempotent_replay
        assert replay.intent == ready
        assert service.observe_pending().examined == 0

    assert len(cluster.requests) == previous_kubernetes_requests
    assert len(warmup_engine.requests) == 2


def _warmup_body(tmp_path: Path) -> Path:
    path = tmp_path / "warmup.wav"
    path.write_bytes(_WARMUP_BODY)
    return path


def _warmup_digest() -> str:
    return "sha256:" + hashlib.sha256(_WARMUP_BODY).hexdigest()


def test_a_declared_load_budget_covers_a_cold_load_the_deployment_default_would_have_cut(
    tmp_path: Path,
) -> None:
    """#1250: a normal cold load must not be reported as an exceeded budget.

    The engine reaches /health about 240 s after the controller creates its Pod
    (measured twice on the cluster). With the 180 s default in force, a prepare that
    was simply still loading answered ``warmup_deadline_exceeded`` and sent whoever
    read it after a fault. The approved template now states how long its model may
    take, so the budget follows the model instead of the deployment default.
    """
    cluster = _FakeCluster()
    cluster.ready_after_gets = 5
    runtime, clock = _runtime(
        tmp_path,
        cluster,
        pod_ready_timeout_seconds=2.5,
        poll_interval_seconds=1.0,
    )

    observation = runtime.prepare(build_request(), build_template(load_budget_seconds=600))

    assert observation.observed_instance_state is ObservedInstanceState.READY
    assert observation.error_code is None
    # Five polls of one fake second each: three of them are past the 2.5 s the
    # deployment default allowed, so only the declared budget can cover them.
    assert len(clock.sleeps) == 4


def test_a_declared_load_budget_still_names_an_overrun(tmp_path: Path) -> None:
    """A budget that is really exceeded is still a fault, not quiet progress."""
    cluster = _FakeCluster()
    cluster.ready_after_gets = None
    runtime, _clock = _runtime(
        tmp_path,
        cluster,
        pod_ready_timeout_seconds=600.0,
        poll_interval_seconds=1.0,
    )

    observation = runtime.prepare(build_request(), build_template(load_budget_seconds=2))

    assert observation.observed_instance_state is ObservedInstanceState.LOADING
    assert observation.error_code is RuntimeIntentErrorCode.WARMUP_DEADLINE_EXCEEDED


def test_the_deployment_default_budget_covers_a_measured_cold_load() -> None:
    """The fallback for a template that declares nothing is calibrated, not guessed."""
    settings = KubernetesRuntimeSettings(namespace=NAMESPACE)
    # Measured on MegaCube: 3m47s and 4m10s from Pod creation to /health 200.
    assert settings.pod_ready_timeout_seconds >= 300
