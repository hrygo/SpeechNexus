"""Node runtime adapter backed by the local container daemon.

The adapter only ever acts on an approved template: the local image id is
verified against the template's pinned digest before anything is created, the
container carries labels that make its identity discoverable after a controller
restart, host mounts come from the template's approved read-only artifacts, and
no shell string is ever built from a request. A stop becomes evidence only after
the container exited *and* its removal was confirmed, which is what the caller
needs before releasing reserved capacity.
"""

from __future__ import annotations

import secrets
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import wraps
from ipaddress import ip_address
from typing import Any, Final, ParamSpec, TypeVar

import httpx

from speechnexus_node_controller.domain.gpu_budget import (
    GpuBudget,
    GpuBudgetUndeclaredError,
    resolve_gpu_budget,
)
from speechnexus_node_controller.domain.intents import (
    InstanceObservation,
    IntentConflictError,
    MemoryArchitecture,
    NativeRuntimeEvidence,
    NativeRuntimeIdentity,
    ObservedInstanceState,
    RuntimeActionKind,
    RuntimeControllerUnavailableError,
    RuntimeInstanceIntentRequest,
    RuntimeIntentErrorCode,
    RuntimeMemoryVector,
    UnapprovedRuntimeTemplateError,
)
from speechnexus_node_controller.domain.ports import StopCheckpointStore
from speechnexus_node_controller.domain.stop_checkpoint import StopCheckpoint
from speechnexus_node_controller.domain.templates import (
    NANO_CPUS_PER_MILLICORE,
    ApprovedRuntimeTemplate,
    EngineAuthKind,
    ReadinessKind,
    WarmupRequest,
)
from speechnexus_node_controller.infrastructure.docker_api import (
    ContainerState,
    DockerApiError,
    DockerEngineApi,
    DockerUnavailableError,
)
from speechnexus_node_controller.infrastructure.engine_credentials import (
    EngineCredentials,
    engine_environment,
)
from speechnexus_node_controller.infrastructure.engine_warmup import read_warmup_body, run_warmup
from speechnexus_node_controller.infrastructure.native_evidence import (
    controller_artifact_digest,
    template_digest,
)
from speechnexus_node_controller.infrastructure.native_model_directory import probe_model_directory

_P = ParamSpec("_P")
_R = TypeVar("_R")


def _runtime_action(action: str) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Report a daemon failure as an incomplete action instead of a success.

    The controller must never turn an unanswered daemon into a prepared or
    stopped instance, so an infrastructure failure leaves the caller's intent
    unresolved and retryable. Domain refusals raised inside the action (an
    unapproved template or a conflicting instance identity) are not translated.
    """

    def decorate(function: Callable[_P, _R]) -> Callable[_P, _R]:
        @wraps(function)
        def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            try:
                return function(*args, **kwargs)
            except (DockerUnavailableError, DockerApiError) as error:
                raise RuntimeControllerUnavailableError(
                    f"the node runtime did not complete {action}: {type(error).__name__}"
                ) from error

        return wrapped

    return decorate


MANAGED_BY_LABEL: Final = "nexus.managed-by"
MANAGED_BY_VALUE: Final = "speechnexus-node-controller"
NODE_ID_LABEL: Final = "nexus.node-id"
INTENT_ID_LABEL: Final = "nexus.intent-id"
INSTANCE_ID_LABEL: Final = "nexus.instance-id"
GENERATION_LABEL: Final = "nexus.instance-generation"
TEMPLATE_ID_LABEL: Final = "nexus.template-id"
CONFIG_DIGEST_LABEL: Final = "nexus.config-digest"
POOL_ID_LABEL: Final = "nexus.pool-id"
GATEWAY_ID_LABEL: Final = "nexus.gateway-id"
BINDING_REVISION_LABEL: Final = "nexus.binding-revision-id"
MANIFEST_ID_LABEL: Final = "nexus.manifest-id"
FENCING_TOKEN_LABEL: Final = "nexus.fencing-token"

LIBVGPU_CONTAINER_PATH: Final = "/opt/speechnexus/libvgpu.so"


@dataclass(frozen=True, slots=True)
class DockerRuntimeSettings:
    """Bounded timings and naming for one daemon-backed node runtime."""

    stop_timeout_seconds: float = 20.0
    exit_wait_seconds: float = 30.0
    readiness_timeout_seconds: float = 2.0
    name_prefix: str = "speechnexus-instance"
    # Deployment-supplied VRAM budget. The quota never comes from the hardware:
    # unified-memory GPUs report no device memory at all, so the only reliable
    # source is the operator's number.
    gpu_memory_mib: int | None = None
    gpu_total_mib: int | None = None
    gpu_memory_utilization: float | None = None
    libvgpu_path: str | None = None


@dataclass(slots=True)
class _WarmupProgress:
    """One container process's share of a warmup action."""

    instance_id: str
    instance_generation: int
    deadline: float
    started_at: str | None
    completed: int = 0


class DockerNodeRuntime:
    """A ``NodeRuntimePort`` that prepares and stops approved engine containers."""

    def __init__(
        self,
        *,
        api: DockerEngineApi,
        node_id: str,
        stop_checkpoints: StopCheckpointStore,
        settings: DockerRuntimeSettings | None = None,
        engine_credentials: EngineCredentials | None = None,
    ) -> None:
        self._api = api
        self._node_id = node_id
        self._stop_checkpoints = stop_checkpoints
        self._settings = settings or DockerRuntimeSettings()
        self._warmup_progress: dict[tuple[str, int], _WarmupProgress] = {}
        self._warmup_deadlines: dict[tuple[str, int], float] = {}
        self._engine_credentials = engine_credentials

    @_runtime_action("prepare")
    def prepare(
        self, request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> InstanceObservation:
        """Reuse a matching container or create exactly one for this generation."""
        undeclared = self._undeclared_gpu_budget(request, template)
        if undeclared is not None:
            return undeclared
        self._anchor_warmup_budget(request, template)
        environment = self._container_environment(request, template)
        self._require_approved_image(template)
        existing = self._find(request.instance_id, request.instance_generation)
        if existing is not None:
            self._require_same_identity(existing, request, template)
            return self._observation(request, template, existing)

        container_id = self._api.create_container(
            name=self._container_name(request),
            image_reference=template.image_reference,
            command=self._engine_command(template),
            labels=self._labels(request),
            host_config=self._host_config(template),
            environment=environment,
        )
        self._api.start_container(container_id)
        state = self._api.inspect_container(container_id)
        if state is None:
            raise DockerUnavailableError("container disappeared right after start")
        return self._observation(request, template, state)

    @_runtime_action("stop")
    def stop(
        self, request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> InstanceObservation:
        """Pin before acting, commit exit before deletion, then commit release evidence."""
        if request.action is not RuntimeActionKind.STOP or request.target_node_id != self._node_id:
            raise IntentConflictError("the original stop does not belong to this node")
        checkpoint = self._stop_checkpoints.get_stop_checkpoint(request)
        if checkpoint is None:
            existing = self._find(request.instance_id, request.instance_generation)
            if existing is None:
                return self._absent_observation(request, template)
            self._require_stop_identity(existing, request, template)
            checkpoint = self._stop_checkpoints.save_stop_checkpoint(
                StopCheckpoint(request=request, container_id=existing.container_id)
            )
        return self._resume_stop(checkpoint, template)

    @_runtime_action("recover stop")
    def recover_stop(
        self, request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> InstanceObservation:
        """Resume the persisted original stop; never retarget another container."""
        return self.stop(request, template)

    def _resume_stop(
        self, checkpoint: StopCheckpoint, template: ApprovedRuntimeTemplate
    ) -> InstanceObservation:
        request = checkpoint.request
        matching = self._find(request.instance_id, request.instance_generation)
        if matching is not None and matching.container_id != checkpoint.container_id:
            return self._stop_conflict(request, template)
        existing = self._api.inspect_container(checkpoint.container_id)
        if existing is None:
            if checkpoint.exited_at is None:
                return self._absent_observation(request, template)
            return self._released_observation(checkpoint, template)
        self._require_stop_identity(existing, request, template)
        if checkpoint.released_at is not None or (
            checkpoint.exited_at is not None and existing.running
        ):
            return self._stop_conflict(request, template)
        if checkpoint.exited_at is None and existing.running:
            try:
                self._api.stop_container(
                    existing.container_id, timeout_seconds=self._settings.stop_timeout_seconds
                )
            except DockerApiError as error:
                state = self._api.inspect_container(existing.container_id)
                if state is not None and state.running:
                    return self._observation(request, template, state)
                raise DockerUnavailableError(
                    f"container stop failed with {error.status_code}"
                ) from error

        if checkpoint.exited_at is None:
            exit_code = self._wait_for_exit(existing.container_id)
            if exit_code is None:
                return self._inspect_or_absent(request, template, existing.container_id)
            exited = self._api.inspect_container(existing.container_id)
            if exited is None:
                return self._absent_observation(request, template)
            self._require_stop_identity(exited, request, template)
            if exited.running or exited.exit_code != exit_code:
                return self._stop_conflict(request, template)
            checkpoint = self._stop_checkpoints.save_stop_checkpoint(
                replace(checkpoint, exit_code=exit_code, exited_at=datetime.now(UTC))
            )
            existing = exited
        elif existing.exit_code != checkpoint.exit_code:
            return self._stop_conflict(request, template)
        if not self._remove_and_confirm(existing.container_id):
            return self._inspect_or_absent(request, template, existing.container_id)
        self._warmup_progress.pop((existing.container_id, request.instance_generation), None)
        return self._released_observation(checkpoint, template, exited=existing)

    def _released_observation(
        self,
        checkpoint: StopCheckpoint,
        template: ApprovedRuntimeTemplate,
        *,
        exited: ContainerState | None = None,
    ) -> InstanceObservation:
        if (
            self._find(checkpoint.request.instance_id, checkpoint.request.instance_generation)
            is not None
        ):
            return self._stop_conflict(checkpoint.request, template)
        self._warmup_deadlines.pop(
            (checkpoint.request.instance_id, checkpoint.request.instance_generation), None
        )
        if checkpoint.released_at is None:
            checkpoint = self._stop_checkpoints.save_stop_checkpoint(
                replace(checkpoint, released_at=datetime.now(UTC))
            )
        return InstanceObservation(
            instance_id=checkpoint.request.instance_id,
            instance_generation=checkpoint.request.instance_generation,
            approved_template_id=template.template_id,
            config_digest=checkpoint.request.config_digest,
            observed_instance_state=(
                ObservedInstanceState.STOPPED if exited else ObservedInstanceState.ABSENT
            ),
            observed_peak_memory=(
                self._observed_memory(checkpoint.request, exited) if exited else None
            ),
            stop_evidence=checkpoint.evidence(),
        )

    @staticmethod
    def _stop_conflict(
        request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> InstanceObservation:
        return InstanceObservation(
            instance_id=request.instance_id,
            instance_generation=request.instance_generation,
            approved_template_id=template.template_id,
            config_digest=request.config_digest,
            observed_instance_state=ObservedInstanceState.QUARANTINED,
            quarantine_reason="the pinned stop target no longer matches its recorded facts",
        )

    def _require_stop_identity(
        self,
        state: ContainerState,
        request: RuntimeInstanceIntentRequest,
        template: ApprovedRuntimeTemplate,
    ) -> None:
        self._require_same_identity(state, request, template)
        expected = self._labels(request)
        if any(
            state.labels.get(name) != value
            for name, value in expected.items()
            if name not in {INTENT_ID_LABEL, FENCING_TOKEN_LABEL}
        ):
            raise IntentConflictError("the pinned stop target belongs to another runtime identity")

    @_runtime_action("inspect")
    def inspect(
        self,
        request: RuntimeInstanceIntentRequest,
        template: ApprovedRuntimeTemplate,
        *,
        resumed: bool = False,
    ) -> InstanceObservation | None:
        """Read-only observation; it never fabricates stop evidence.

        ``resumed`` marks an intent the controller only re-observed after a
        restart. A resumed warmup action without an in-memory anchor is
        reported as ``warming_up`` instead of receiving a fresh budget.
        """
        state = self._find(request.instance_id, request.instance_generation)
        if state is None:
            return self._absent_observation(request, template)
        if (
            state.labels.get(TEMPLATE_ID_LABEL) != template.template_id
            or state.labels.get(CONFIG_DIGEST_LABEL) != request.config_digest
        ):
            return InstanceObservation(
                instance_id=request.instance_id,
                instance_generation=request.instance_generation,
                approved_template_id=template.template_id,
                config_digest=request.config_digest,
                observed_instance_state=ObservedInstanceState.QUARANTINED,
                quarantine_reason="container labels do not match the recorded intent",
            )
        return self._observation(request, template, state, resumed=resumed)

    @_runtime_action("read native identity")
    def native_identity(
        self, request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> NativeRuntimeIdentity | None:
        """Read the exact approved process from the daemon without sending a probe."""
        state = self._find(request.instance_id, request.instance_generation)
        return self._native_identity(request, template, state)

    @_runtime_action("probe native continuity")
    def probe_native_continuity(
        self,
        request: RuntimeInstanceIntentRequest,
        template: ApprovedRuntimeTemplate,
        expected: NativeRuntimeIdentity,
    ) -> str | None:
        """Read the generation's authenticated model directory between matching daemon facts."""
        deadline = time.monotonic() + self._settings.readiness_timeout_seconds
        before = self._find(request.instance_id, request.instance_generation)
        if before is None or self._native_identity(request, template, before) != expected:
            return None
        port = template.readiness.port
        address = next(iter(self._literal_addresses(before)), None)
        if address is None or port is None or time.monotonic() >= deadline:
            return None
        served_model = probe_model_directory(
            address,
            port,
            template,
            self._engine_auth_headers(request, template)["Authorization"],
            deadline=deadline,
            monotonic=time.monotonic,
        )
        if served_model is None or time.monotonic() >= deadline:
            return None
        after = self._find(request.instance_id, request.instance_generation)
        if (
            after is None
            or self._native_identity(request, template, after) != expected
            or address not in self._literal_addresses(after)
            or time.monotonic() >= deadline
        ):
            return None
        return served_model

    def _native_identity(
        self,
        request: RuntimeInstanceIntentRequest,
        template: ApprovedRuntimeTemplate,
        state: ContainerState | None,
    ) -> NativeRuntimeIdentity | None:
        if (
            state is None
            or state.started_at is None
            or not self._running_process(state)
            or request.action is not RuntimeActionKind.PREPARE
            or template.engine_auth is EngineAuthKind.NONE
            or request.approved_template_id != template.template_id
            or request.pool_id not in template.allowed_pool_ids
            or state.labels.get(INTENT_ID_LABEL) != request.intent_id
            or state.labels.get(FENCING_TOKEN_LABEL) != str(request.fencing_token)
            or not self._engine_auth_matches(request, template, state)
            or not self._resource_config_matches(template, state)
        ):
            return None
        try:
            # Docker has no separate Pod sandbox identity. Both IDs refer to the
            # daemon's container, and StartedAt pins this run of its process.
            return NativeRuntimeIdentity(state.container_id, state.container_id, state.started_at)
        except ValueError:
            return None

    def _require_approved_image(self, template: ApprovedRuntimeTemplate) -> None:
        identity = self._api.inspect_image(template.image_reference)
        if identity is None or identity.image_id != template.image_digest:
            raise UnapprovedRuntimeTemplateError(
                f"image {template.image_reference} is not the approved digest "
                f"{template.image_digest}"
            )

    def _find(self, instance_id: str, instance_generation: int) -> ContainerState | None:
        return self._api.find_container(
            {
                MANAGED_BY_LABEL: MANAGED_BY_VALUE,
                NODE_ID_LABEL: self._node_id,
                INSTANCE_ID_LABEL: instance_id,
                GENERATION_LABEL: str(instance_generation),
            }
        )

    @staticmethod
    def _require_same_identity(
        state: ContainerState,
        request: RuntimeInstanceIntentRequest,
        template: ApprovedRuntimeTemplate,
    ) -> None:
        if (
            state.labels.get(TEMPLATE_ID_LABEL) != template.template_id
            or state.labels.get(CONFIG_DIGEST_LABEL) != request.config_digest
        ):
            raise IntentConflictError(
                f"instance {request.instance_id} generation {request.instance_generation} already "
                "carries another template or configuration digest"
            )

    def _labels(self, request: RuntimeInstanceIntentRequest) -> dict[str, str]:
        return {
            MANAGED_BY_LABEL: MANAGED_BY_VALUE,
            NODE_ID_LABEL: self._node_id,
            INTENT_ID_LABEL: request.intent_id,
            INSTANCE_ID_LABEL: request.instance_id,
            GENERATION_LABEL: str(request.instance_generation),
            TEMPLATE_ID_LABEL: request.approved_template_id,
            CONFIG_DIGEST_LABEL: request.config_digest,
            POOL_ID_LABEL: request.pool_id,
            GATEWAY_ID_LABEL: request.gateway_id,
            BINDING_REVISION_LABEL: request.binding_revision_id,
            MANIFEST_ID_LABEL: request.manifest_id,
            FENCING_TOKEN_LABEL: str(request.fencing_token),
        }

    def _undeclared_gpu_budget(
        self, request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> InstanceObservation | None:
        """Refuse before the daemon is touched: a bound the deployment cannot state.

        The engine's own default would take 92% of the card, so "no statement" is
        not a neutral setting and this driver will not start the container on it
        (#1262). Nothing is created, so the refusal is a configuration fact rather
        than a failed instance.
        """
        try:
            self._gpu_budget(template)
        except GpuBudgetUndeclaredError as error:
            return InstanceObservation(
                instance_id=request.instance_id,
                instance_generation=request.instance_generation,
                approved_template_id=template.template_id,
                config_digest=request.config_digest,
                observed_instance_state=ObservedInstanceState.FAILED,
                error_code=RuntimeIntentErrorCode.GPU_BUDGET_UNDECLARED,
                quarantine_reason=error.reason,
                nothing_was_created=True,
            )
        return None

    def _gpu_budget(self, template: ApprovedRuntimeTemplate) -> GpuBudget | None:
        """The VRAM bound this deployment states for this template, or a refusal."""
        return resolve_gpu_budget(
            gpu_device_count=template.gpu_device_count,
            budget_mib=self._settings.gpu_memory_mib,
            total_mib=self._settings.gpu_total_mib,
            utilization=self._settings.gpu_memory_utilization,
        )

    def _gpu_quota_applies(self, template: ApprovedRuntimeTemplate) -> bool:
        """A GPU template whose VRAM this deployment can also enforce with libvgpu."""
        return bool(template.gpu_device_count) and self._settings.gpu_memory_mib is not None

    def _engine_command(self, template: ApprovedRuntimeTemplate) -> tuple[str, ...] | None:
        """Template command plus the utilization implied by the deployment's cap.

        The approved template must not carry a GPU memory number: the same file is
        approved for a production card and for a development box, and a constant
        there is correct for exactly one of them.

        ``None`` stays ``None``: a template without a command means "use the image
        entrypoint", and inventing an empty list there would change that.
        """
        if template.command is None:
            return None
        command = tuple(template.command)
        budget = self._gpu_budget(template)
        if budget is None or "--gpu-memory-utilization" in command:
            return command
        return (*command, *budget.argument)

    def _libvgpu_bind(self, template: ApprovedRuntimeTemplate) -> str | None:
        """The read-only bind that makes the VRAM cap enforceable inside the container."""
        if not self._gpu_quota_applies(template):
            return None
        path = self._settings.libvgpu_path
        if path is None:
            return None
        return f"{path}:{LIBVGPU_CONTAINER_PATH}:ro"

    def _gpu_environment(self, template: ApprovedRuntimeTemplate) -> tuple[str, ...]:
        """The two variables that make libvgpu cap this container's VRAM.

        ``CUDA_DEVICE_MEMORY_LIMIT`` is the budget libvgpu enforces; ``LD_PRELOAD``
        is what gets libvgpu loaded before the CUDA driver is touched.
        """
        if not self._gpu_quota_applies(template):
            return ()
        if self._settings.libvgpu_path is None:
            return ()
        return (
            f"CUDA_DEVICE_MEMORY_LIMIT={self._settings.gpu_memory_mib}m",
            f"LD_PRELOAD={LIBVGPU_CONTAINER_PATH}",
        )

    def _host_config(self, template: ApprovedRuntimeTemplate) -> dict[str, Any]:
        host_config: dict[str, Any] = {
            "Binds": [f"{bind.source}:{bind.target}:ro" for bind in template.read_only_binds],
            "Privileged": False,
            "AutoRemove": False,
            # An init process forwards signals and reaps children, so a graceful
            # stop reaches the engine instead of being ignored by PID 1.
            "Init": True,
            "SecurityOpt": ["no-new-privileges"],
            "CapDrop": ["ALL"],
            "RestartPolicy": {"Name": "no"},
            "Memory": template.container_memory_limit_bytes,
            # Docker interprets equal Memory/MemorySwap as no additional swap.
            "MemorySwap": template.container_memory_limit_bytes,
        }
        if template.initial_cpu_limit_millicores is not None:
            host_config["NanoCpus"] = (
                template.initial_cpu_limit_millicores * NANO_CPUS_PER_MILLICORE
            )
        shim = self._libvgpu_bind(template)
        if shim is not None:
            host_config["Binds"].append(shim)
        if template.gpu_device_count:
            host_config["DeviceRequests"] = [
                {
                    "Driver": "nvidia",
                    "Count": template.gpu_device_count,
                    "Capabilities": [["gpu"]],
                }
            ]
        if template.network_name is not None:
            host_config["NetworkMode"] = template.network_name
        return host_config

    def _container_name(self, request: RuntimeInstanceIntentRequest) -> str:
        sanitized = "".join(
            character if character.isalnum() or character in "_.-" else "-"
            for character in request.instance_id
        )
        return f"{self._settings.name_prefix}-{sanitized}-g{request.instance_generation}"

    def _wait_for_exit(self, container_id: str) -> int | None:
        try:
            return self._api.wait_container(
                container_id, timeout_seconds=self._settings.exit_wait_seconds
            )
        except DockerApiError, DockerUnavailableError:
            return None

    def _remove_and_confirm(self, container_id: str) -> bool:
        try:
            self._api.remove_container(container_id)
        except DockerApiError, DockerUnavailableError:
            return False
        return self._api.inspect_container(container_id) is None

    def _inspect_or_absent(
        self,
        request: RuntimeInstanceIntentRequest,
        template: ApprovedRuntimeTemplate,
        container_id: str,
    ) -> InstanceObservation:
        state = self._api.inspect_container(container_id)
        if state is None:
            return self._absent_observation(request, template)
        return self._observation(request, template, state)

    def _is_ready(self, template: ApprovedRuntimeTemplate, state: ContainerState) -> bool:
        if not state.running:
            return False
        if template.readiness.kind is ReadinessKind.PROCESS_RUNNING:
            return True
        port = template.readiness.port
        if port is None:
            return False
        for address in state.network_addresses:
            if template.readiness.kind is ReadinessKind.HTTP_STATUS_OK:
                if self._http_ready(address, port, template.readiness.path):
                    return True
                continue
            try:
                with socket.create_connection(
                    (address, port), timeout=self._settings.readiness_timeout_seconds
                ):
                    return True
            except OSError:
                continue
        return False

    def _http_ready(self, address: str, port: int, path: str | None) -> bool:
        """Read headers from the inspected container IP; never proxy or redirect."""
        if path is None:
            return False
        try:
            literal = ip_address(address)
        except ValueError:
            return False
        host = f"[{literal}]" if literal.version == 6 else str(literal)
        try:
            with (
                httpx.Client(
                    trust_env=False,
                    follow_redirects=False,
                    timeout=self._settings.readiness_timeout_seconds,
                ) as client,
                client.stream("GET", f"http://{host}:{port}{path}") as response,
            ):
                return response.status_code == 200
        except httpx.HTTPError:
            return False

    def _observation(
        self,
        request: RuntimeInstanceIntentRequest,
        template: ApprovedRuntimeTemplate,
        state: ContainerState,
        *,
        resumed: bool = False,
    ) -> InstanceObservation:
        if not self._engine_auth_matches(request, template, state):
            self._warmup_progress.pop((state.container_id, request.instance_generation), None)
            return InstanceObservation(
                instance_id=request.instance_id,
                instance_generation=request.instance_generation,
                approved_template_id=template.template_id,
                config_digest=request.config_digest,
                observed_instance_state=ObservedInstanceState.QUARANTINED,
                observed_peak_memory=self._observed_memory(request, state),
                quarantine_reason=(
                    "container identity, environment or native authentication "
                    "configuration is not approved"
                ),
            )
        if state.running and not self._resource_config_matches(template, state):
            return InstanceObservation(
                instance_id=request.instance_id,
                instance_generation=request.instance_generation,
                approved_template_id=template.template_id,
                config_digest=request.config_digest,
                observed_instance_state=ObservedInstanceState.QUARANTINED,
                observed_peak_memory=self._observed_memory(request, state),
                quarantine_reason="container resource/network configuration is not approved",
            )
        observed_state = self._observed_state(request, template, state, resumed=resumed)
        warmup_error = (
            self._warmup_error(request, state)
            if observed_state is ObservedInstanceState.WARMING_UP
            else None
        )
        native_evidence = None
        if (
            observed_state is ObservedInstanceState.READY
            and request.action is RuntimeActionKind.PREPARE
            and template.engine_auth is not EngineAuthKind.NONE
        ):
            try:
                assert state.image_id is not None
                native_evidence = NativeRuntimeEvidence(
                    state.image_id,
                    template_digest(template),
                    controller_artifact_digest(),
                    template.engine_auth.value,
                    datetime.now(UTC),
                )
            except OSError, ValueError:
                # Existing readiness remains available; qualification must fail closed.
                native_evidence = None
        return InstanceObservation(
            instance_id=request.instance_id,
            instance_generation=request.instance_generation,
            approved_template_id=template.template_id,
            config_digest=request.config_digest,
            observed_instance_state=observed_state,
            observed_peak_memory=self._observed_memory(request, state),
            error_code=warmup_error,
            native_runtime_evidence=native_evidence,
            native_runtime_identity=(
                self._native_identity(request, template, state)
                if native_evidence is not None
                else None
            ),
        )

    def _warmup_error(
        self, request: RuntimeInstanceIntentRequest, state: ContainerState
    ) -> RuntimeIntentErrorCode | None:
        """Name an exhausted warmup budget without changing its observation.

        The action stays ``warming_up`` and keeps its peak reservation, so the
        reason is observable without pretending the instance failed, became
        ready, or released capacity. A resumed action without an in-memory
        anchor has no measured deadline and therefore no reason to report.
        """
        progress = self._warmup_progress.get((state.container_id, request.instance_generation))
        if progress is not None and time.monotonic() >= progress.deadline:
            return RuntimeIntentErrorCode.WARMUP_DEADLINE_EXCEEDED
        return None

    @staticmethod
    def _absent_observation(
        request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> InstanceObservation:
        return InstanceObservation(
            instance_id=request.instance_id,
            instance_generation=request.instance_generation,
            approved_template_id=template.template_id,
            config_digest=request.config_digest,
            observed_instance_state=ObservedInstanceState.ABSENT,
            stop_evidence=None,
        )

    def _observed_state(
        self,
        request: RuntimeInstanceIntentRequest,
        template: ApprovedRuntimeTemplate,
        state: ContainerState,
        *,
        resumed: bool = False,
    ) -> ObservedInstanceState:
        if state.status == "created":
            return ObservedInstanceState.PREPARING
        if state.status == "running":
            if template.readiness.kind is ReadinessKind.HTTP_WARMUP_OK:
                return self._warmup_state(request, template, state, resumed=resumed)
            return (
                ObservedInstanceState.READY
                if self._is_ready(template, state)
                else ObservedInstanceState.LOADING
            )
        if state.status == "paused":
            return ObservedInstanceState.DRAINING
        if state.status == "restarting":
            return ObservedInstanceState.LOADING
        if state.status in {"exited", "dead", "removing"}:
            return ObservedInstanceState.STOPPED
        return ObservedInstanceState.FAILED

    def _warmup_state(
        self,
        request: RuntimeInstanceIntentRequest,
        template: ApprovedRuntimeTemplate,
        state: ContainerState,
        *,
        resumed: bool = False,
    ) -> ObservedInstanceState:
        """Spend one bounded warmup action and never exceed its single deadline.

        ``warmup.timeout_seconds`` bounds the whole action, anchored when the
        first prepare for this instance begins, before image verification or any
        create/start/inspect call, and never later than the intent's
        ``deadline_at``. Address selection, every attempt and every response read
        share the remaining budget, so ``attempts`` cannot multiply the
        wall-clock bound. The anchor is kept for the whole
        ``(instance_id, instance_generation)`` action and survives container
        replacement, so a replacement container inherits the original deadline
        instead of restarting it. The action ends at readiness, a confirmed
        stop/release or a generation change.

        A ``resumed`` intent is one the controller persisted and only re-observed.
        After a restart it has no in-memory anchor: without one it keeps
        reporting ``warming_up`` without creating a deadline, probing or posting,
        so a restart cannot grant a second window for the same action. When this
        process still holds the action's anchor or progress, it spends only the
        remaining budget.
        """
        port = template.readiness.port
        warmup = template.readiness.warmup
        if port is None or warmup is None:
            return ObservedInstanceState.LOADING
        if not self._running_process(state):
            return ObservedInstanceState.WARMING_UP
        key = (state.container_id, request.instance_generation)
        anchor_key = (request.instance_id, request.instance_generation)
        progress = self._warmup_progress.get(key)
        if progress is not None and progress.completed >= warmup.attempts:
            return (
                ObservedInstanceState.READY
                if progress.started_at == state.started_at
                else ObservedInstanceState.WARMING_UP
            )
        if request.action is not RuntimeActionKind.PREPARE:
            # A stop or drain observation never starts or spends the action budget.
            return ObservedInstanceState.WARMING_UP
        if resumed and progress is None and anchor_key not in self._warmup_deadlines:
            # Only the durable intent survived the restart: this process never
            # started the action, so it has no remaining budget to spend.
            return ObservedInstanceState.WARMING_UP
        if progress is None:
            for stale in [
                stale
                for stale, previous in self._warmup_progress.items()
                if stale != key
                and previous.instance_id == request.instance_id
                and previous.instance_generation == request.instance_generation
            ]:
                # A container that vanished cannot continue its old successes.
                self._warmup_progress.pop(stale, None)
            deadline = self._warmup_deadlines.get(anchor_key)
            if deadline is None:
                deadline = self._warmup_budget_deadline(request, warmup)
                self._warmup_deadlines[anchor_key] = deadline
            progress = _WarmupProgress(
                instance_id=request.instance_id,
                instance_generation=request.instance_generation,
                deadline=deadline,
                started_at=state.started_at,
            )
            self._warmup_progress[key] = progress
        elif progress.started_at != state.started_at:
            progress.started_at = state.started_at
            progress.completed = 0
        now = time.monotonic()
        if now >= progress.deadline:
            return ObservedInstanceState.WARMING_UP
        address = self._warmup_address(
            self._literal_addresses(state),
            port,
            deadline=min(progress.deadline, now + self._settings.readiness_timeout_seconds),
        )
        if address is None:
            return (
                ObservedInstanceState.WARMING_UP
                if time.monotonic() >= progress.deadline
                else ObservedInstanceState.LOADING
            )
        body = read_warmup_body(warmup)
        if body is not None and self._run_warmup(
            address,
            port,
            warmup,
            body,
            attempt=progress.completed + 1,
            headers=self._engine_auth_headers(request, template),
            deadline=progress.deadline,
        ):
            current = self._api.inspect_container(state.container_id)
            if (
                current is None
                or not self._running_process(current)
                or current.container_id != state.container_id
                or current.started_at != state.started_at
                or address not in self._literal_addresses(current)
                or not self._engine_auth_matches(request, template, current)
                or not self._resource_config_matches(template, current)
            ):
                progress.completed = 0
                return ObservedInstanceState.WARMING_UP
            if time.monotonic() < progress.deadline:
                progress.completed += 1
        if progress.completed >= warmup.attempts:
            self._warmup_deadlines.pop(anchor_key, None)
            return ObservedInstanceState.READY
        return ObservedInstanceState.WARMING_UP

    @staticmethod
    def _running_process(state: ContainerState) -> bool:
        return state.status == "running" and state.running and not state.restarting

    @staticmethod
    def _resource_config_matches(template: ApprovedRuntimeTemplate, state: ContainerState) -> bool:
        return (
            state.memory_limit_bytes == template.container_memory_limit_bytes
            and state.memory_swap_limit_bytes == template.container_memory_limit_bytes
            and (
                template.initial_cpu_limit_millicores is None
                or state.nano_cpus
                == template.initial_cpu_limit_millicores * NANO_CPUS_PER_MILLICORE
            )
            and (template.network_name is None or state.network_mode == template.network_name)
        )

    def _anchor_warmup_budget(
        self, request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> None:
        """Start the single warmup budget before any daemon work for this action.

        Image verification, container creation, start and the running-state
        inspection are all part of the same action. The deadline belongs to the
        ``(instance_id, instance_generation)`` action, not to one container, so
        replacement containers keep spending the same budget. It is dropped only
        when the action becomes ready, a stop/release is confirmed, or the
        generation changes.
        """
        warmup = template.readiness.warmup
        if (
            request.action is not RuntimeActionKind.PREPARE
            or template.readiness.kind is not ReadinessKind.HTTP_WARMUP_OK
            or warmup is None
        ):
            return
        action = (request.instance_id, request.instance_generation)
        for other in [
            other
            for other in self._warmup_deadlines
            if other[0] == request.instance_id and other[1] != request.instance_generation
        ]:
            self._warmup_deadlines.pop(other, None)
        self._warmup_deadlines.setdefault(action, self._warmup_budget_deadline(request, warmup))

    @staticmethod
    def _warmup_budget_deadline(
        request: RuntimeInstanceIntentRequest, warmup: WarmupRequest
    ) -> float:
        """One action's deadline: the template budget capped by ``deadline_at``.

        A deadline that already passed yields an exhausted budget, so the next
        observation stays non-ready without probing or posting.
        """
        started = time.monotonic()
        remaining = (request.deadline_at - datetime.now(UTC)).total_seconds()
        return started + min(warmup.timeout_seconds, remaining)

    def _container_environment(
        self, request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> tuple[str, ...]:
        """Template-declared environment first, then the per-generation credential."""
        declared = tuple(f"{name}={value}" for name, value in template.environment)
        return (
            declared + self._engine_environment(request, template) + self._gpu_environment(template)
        )

    def _managed_environment(
        self, request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> dict[str, str]:
        """The environment entries this controller owns; image ENV is not one of them.

        Raises :class:`UnapprovedRuntimeTemplateError` only when a template asks for
        native authentication the node cannot supply; callers that must answer a
        boolean check whether credentials exist first.
        """
        managed = {name: f"{name}={value}" for name, value in template.environment}
        for item in self._engine_environment(request, template) + self._gpu_environment(template):
            name, _, _ = item.partition("=")
            managed[name] = item
        return managed

    def _engine_environment(
        self, request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> tuple[str, ...]:
        return tuple(
            f"{name}={value}"
            for name, value in engine_environment(
                request,
                template,
                node_id=self._node_id,
                credentials=self._engine_credentials,
            )
        )

    def _engine_auth_headers(
        self, request: RuntimeInstanceIntentRequest, template: ApprovedRuntimeTemplate
    ) -> dict[str, str]:
        environment = self._engine_environment(request, template)
        if not environment:
            return {}
        return {"Authorization": "Bearer " + environment[0].partition("=")[2]}

    def _engine_auth_matches(
        self,
        request: RuntimeInstanceIntentRequest,
        template: ApprovedRuntimeTemplate,
        state: ContainerState,
    ) -> bool:
        if request.target_node_id != self._node_id:
            return False
        if template.engine_auth is not EngineAuthKind.NONE and self._engine_credentials is None:
            return False
        expected_labels = self._labels(request)
        if any(
            state.labels.get(name) != value
            for name, value in expected_labels.items()
            if name not in {INTENT_ID_LABEL, FENCING_TOKEN_LABEL}
        ):
            return False
        # Only the entries the controller manages are part of the launch identity.
        # Docker reports the image's own ENV (PATH, LANG, ...) in Config.Env as
        # well, so comparing the whole tuple would quarantine every real container.
        expected = self._managed_environment(request, template)
        actual: dict[str, str] = {}
        occurrences: dict[str, int] = {}
        for item in state.environment:
            name, separator, _ = item.partition("=")
            if separator:
                actual[name] = item
                occurrences[name] = occurrences.get(name, 0) + 1
        for name, value in expected.items():
            if occurrences.get(name, 0) > 1:
                return False
            if name == "VLLM_API_KEY":
                if not secrets.compare_digest(actual.get(name, ""), value):
                    return False
            elif actual.get(name) != value:
                return False
        if template.engine_auth is EngineAuthKind.NONE:
            return True
        return state.image_id == template.image_digest and state.command == template.command

    @staticmethod
    def _literal_addresses(state: ContainerState) -> tuple[str, ...]:
        literals: list[str] = []
        for address in state.network_addresses:
            try:
                literals.append(str(ip_address(address)))
            except ValueError:
                continue
        return tuple(literals)

    def _warmup_address(
        self, addresses: tuple[str, ...], port: int, *, deadline: float
    ) -> str | None:
        """Select before POST within the caller's budget; never retry at another IP."""
        for address in addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                with socket.create_connection((address, port), timeout=remaining):
                    return address if time.monotonic() < deadline else None
            except OSError:
                continue
        return None

    def _run_warmup(
        self,
        address: str,
        port: int,
        warmup: WarmupRequest,
        body: bytes,
        *,
        attempt: int,
        deadline: float,
        headers: dict[str, str] | None = None,
    ) -> bool:
        return run_warmup(
            address,
            port,
            warmup,
            body,
            attempt=attempt,
            deadline=deadline,
            headers=headers,
            monotonic=time.monotonic,
        )

    @staticmethod
    def _observed_memory(
        request: RuntimeInstanceIntentRequest, state: ContainerState
    ) -> RuntimeMemoryVector | None:
        peak_bytes = state.memory_peak_bytes
        if peak_bytes is None or peak_bytes <= 0:
            return None
        if request.reserved_memory.architecture is MemoryArchitecture.UNIFIED_MEMORY:
            return RuntimeMemoryVector(unified_memory_bytes=peak_bytes)
        return RuntimeMemoryVector(host_memory_bytes=peak_bytes)
