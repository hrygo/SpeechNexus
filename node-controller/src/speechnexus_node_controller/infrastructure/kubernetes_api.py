"""Minimal Kubernetes pod API client for the restricted node controller.

Only the operations the controller needs are exposed, and every request is fixed
by the caller: this module never accepts an arbitrary namespace, an arbitrary
verb, or an unapproved pod manifest. The controller talks to the API server with
the ServiceAccount credential it runs under, because that credential is the
identity the documented Role grants pod permissions to; a kubeconfig mounted from
the host would be a second, unaccountable credential on disk and is not read.

The credential's own subject is checked against the configured namespace and
ServiceAccount during construction: launching as another identity would otherwise
start cleanly and fail every request later with ``403``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import math
import os
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol

import httpx

from speechnexus_node_controller.domain.canonical_json import (
    APP_MANAGED_BY_LABEL,
    MANAGED_BY_CONTROLLER_VALUE,
)
from speechnexus_node_controller.domain.intents import IntentConflictError

SERVICE_ACCOUNT_DIR: Final = Path("/var/run/secrets/kubernetes.io/serviceaccount")
SERVICE_ACCOUNT_TOKEN_PATH: Final = SERVICE_ACCOUNT_DIR / "token"
SERVICE_ACCOUNT_CA_BUNDLE_PATH: Final = SERVICE_ACCOUNT_DIR / "ca.crt"
DEFAULT_API_PORT: Final = 443
ENGINE_CONTAINER_NAME: Final = "engine"
_LEGACY_POD_MANAGED_BY_LABEL: Final = "speechnexus.io/managed-by"
_MERGE_PATCH_HEADERS: Final = {"Content-Type": "application/merge-patch+json"}


class KubernetesUnavailableError(Exception):
    """The API server could not be reached, or the node credential is unusable."""


class KubernetesRequestTimeoutError(KubernetesUnavailableError):
    """A request exceeded its time bound before the API supplied a fact."""


class KubernetesOwnershipError(IntentConflictError):
    """Refusal to patch or delete a resource lacking controller managed-by ownership."""


class KubernetesApiError(Exception):
    """The API server answered with an error status."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"Kubernetes API answered {status_code}: {message}")
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class PodState:
    """The subset of pod facts the controller reasons about.

    ``uid`` is the pod's immutable identity: a pod of the same name recreated
    after deletion receives a new one, which is what makes stop fencing possible.
    """

    name: str
    uid: str
    phase: str
    labels: dict[str, str]
    annotations: dict[str, str]
    ready: bool
    pod_ip: str | None
    image: str | None
    # The actual image and engine container IDs reported by the kubelet. An
    # approved image pins the bytes, while the container ID fences replacement.
    image_id: str | None = None
    exit_code: int | None = None
    # A deleted Pod answers reads for as long as its grace period lasts. It can
    # still carry a stale Ready condition in that window, so the flag is part of
    # the observation: a Pod being removed is never "ready".
    deleting: bool = False
    container_id: str | None = None
    engine_launch_digest: str | None = field(default=None, repr=False)
    container_started_at: str | None = None
    node_name: str | None = None
    engine_cpu_limit: str | None = None
    engine_memory_limit: str | None = None
    applied_cpu_limit: str | None = None
    applied_memory_limit: str | None = None


@dataclass(frozen=True, slots=True)
class PodEvent:
    """One event recorded for a Pod, reduced to the fields that classify it.

    The message is deliberately not carried. An event message holds node names,
    image references and free text written by other cluster components, and this
    class is what the driver is allowed to reason from; keeping the text out of
    the process is what keeps it out of an observation.
    """

    reason: str
    event_type: str
    involved_uid: str


@dataclass(frozen=True, slots=True)
class ConfigMapState:
    """Bounded ConfigMap receipt projection scoped to the controller namespace."""

    name: str
    uid: str
    labels: dict[str, str]
    annotations: dict[str, str]
    data: dict[str, str]
    immutable: bool = False


class KubernetesPodApi(Protocol):
    """The API server surface the node runtime adapter depends on."""

    def ping(self) -> None: ...

    def get_pod(self, name: str, *, timeout_seconds: float | None = None) -> PodState | None: ...

    def snapshot_pod(self, name: str) -> tuple[PodState, str] | None: ...

    def list_pod_events(self, name: str, *, uid: str | None = None) -> tuple[PodEvent, ...]: ...

    def watch_deleted_pod(
        self, name: str, *, uid: str, resource_version: str, timeout_seconds: float
    ) -> PodState | None: ...

    def create_pod(
        self, manifest: Mapping[str, Any], *, timeout_seconds: float | None = None
    ) -> PodState: ...

    def delete_pod(
        self,
        name: str,
        *,
        uid: str | None = None,
        grace_period_seconds: float | None = None,
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class KubernetesApiSettings:
    """Where the in-cluster API server is and which identity must answer."""

    namespace: str
    service_account_name: str
    request_timeout_seconds: float = 10.0
    # Tests and future out-of-cluster diagnostics pass an explicit endpoint and
    # transport; the default is the in-cluster service address only.
    api_server_url: str | None = None
    token_path: Path = SERVICE_ACCOUNT_TOKEN_PATH
    ca_bundle_path: Path = SERVICE_ACCOUNT_CA_BUNDLE_PATH


class KubernetesApi:
    """Synchronous API server client bound to one namespace and one identity."""

    def __init__(
        self,
        *,
        settings: KubernetesApiSettings,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._namespace = settings.namespace
        token = _read_service_account_token(settings.token_path)
        _require_expected_service_account(token, settings)
        # The endpoint is resolved before the TLS material so a deployment that is
        # not running in a cluster reports that fact rather than a missing bundle.
        base_url = settings.api_server_url or _in_cluster_api_server_url()
        self._verify = _ca_bundle(settings.ca_bundle_path) if transport is None else True
        self._bounded_transport = (
            transport if isinstance(transport, httpx.AsyncBaseTransport) else None
        )
        self._injected_transport = transport is not None
        self._request_timeout_seconds = settings.request_timeout_seconds
        if transport is None:
            transport = httpx.HTTPTransport(verify=self._verify)
        self._client = httpx.Client(
            base_url=base_url,
            transport=transport,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            timeout=settings.request_timeout_seconds,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> KubernetesApi:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()

    def ping(self) -> None:
        """Verify that the API server answers with this credential."""
        self._send("GET", "/version")

    @property
    def namespace(self) -> str:
        return self._namespace

    def get_pod(self, name: str, *, timeout_seconds: float | None = None) -> PodState | None:
        payload = self._send_optional_json(
            "GET", self._pod_path(name), timeout_seconds=timeout_seconds
        )
        if payload is None:
            return None
        return _pod_state(payload)

    def snapshot_pod(self, name: str) -> tuple[PodState, str] | None:
        """Read one Pod and the current collection revision for starting its watch."""
        payload = self._send_json(
            "GET", self._pods_path, params={"fieldSelector": f"metadata.name={name}"}
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise KubernetesApiError(200, "invalid Pod list")
        items = payload["items"]
        if not items:
            return None
        if len(items) != 1:
            raise KubernetesApiError(200, "Pod snapshot matched multiple objects")
        pod = _pod_state(items[0])
        metadata = payload.get("metadata")
        revision = (
            _nonempty_string(metadata.get("resourceVersion"))
            if isinstance(metadata, dict)
            else None
        )
        if pod.name != name or items[0]["metadata"].get("namespace") != self._namespace:
            raise KubernetesApiError(200, "Pod snapshot returned another object")
        if revision is None:
            raise KubernetesApiError(200, "Pod snapshot carries no collection revision")
        return pod, revision

    def list_pod_events(self, name: str, *, uid: str | None = None) -> tuple[PodEvent, ...]:
        """The events the API attributes to one Pod, never another Pod's.

        The selector asks the server for one Pod's events; the client filters on
        ``involvedObject.uid`` as well, because a name is not an identity: an
        event recorded for an earlier Pod that held the same name would otherwise
        explain this generation's state with another generation's failure.
        """
        selectors = ["involvedObject.kind=Pod", f"involvedObject.name={name}"]
        if uid is not None:
            selectors.append(f"involvedObject.uid={uid}")
        payload = self._send_optional_json(
            "GET",
            f"/api/v1/namespaces/{self._namespace}/events",
            params={"fieldSelector": ",".join(selectors)},
        )
        return _pod_events(payload, uid=uid)

    def watch_deleted_pod(
        self, name: str, *, uid: str, resource_version: str, timeout_seconds: float
    ) -> PodState | None:
        """Replay a bounded Pod watch from the revision pinned before deletion."""
        try:
            return asyncio.run(
                self._watch_deleted_pod(
                    name, uid, resource_version, min(timeout_seconds, self._request_timeout_seconds)
                )
            )
        except TimeoutError, httpx.TimeoutException:
            return None
        except httpx.HTTPError as error:
            raise KubernetesUnavailableError(
                f"kubernetes pod watch failed: {type(error).__name__}"
            ) from error

    async def _watch_deleted_pod(
        self, name: str, uid: str, resource_version: str, timeout_seconds: float
    ) -> PodState | None:
        params = {
            "watch": "true",
            "fieldSelector": f"metadata.name={name}",
            "resourceVersion": resource_version,
            "timeoutSeconds": str(max(1, math.ceil(timeout_seconds))),
        }
        async with (
            asyncio.timeout(timeout_seconds),
            self._bounded_client() as client,
            client.stream("GET", self._pods_path, params=params) as response,
        ):
            if response.status_code == 410:
                return None
            if response.status_code >= 400:
                raise KubernetesApiError(response.status_code, "pod watch refused")
            async for line in response.aiter_lines():
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError as error:
                    raise KubernetesApiError(200, "invalid pod watch event") from error
                if not isinstance(event, dict) or not isinstance(event.get("object"), dict):
                    raise KubernetesApiError(200, "invalid pod watch event")
                pod = event["object"]
                if event.get("type") == "ERROR":
                    status = pod.get("code")
                    if status == 410:
                        return None
                    raise KubernetesApiError(
                        status if type(status) is int else 200, "pod watch refused"
                    )
                if event.get("type") != "DELETED":
                    continue
                metadata = pod.get("metadata")
                if isinstance(metadata, dict) and (
                    metadata.get("name"),
                    metadata.get("namespace"),
                    metadata.get("uid"),
                ) == (name, self._namespace, uid):
                    return _pod_state(pod)
        return None

    def create_pod(
        self, manifest: Mapping[str, Any], *, timeout_seconds: float | None = None
    ) -> PodState:
        payload = self._send_json(
            "POST",
            self._pods_path,
            body=dict(manifest),
            timeout_seconds=timeout_seconds,
        )
        return _pod_state(payload)

    def delete_pod(
        self,
        name: str,
        *,
        uid: str | None = None,
        grace_period_seconds: float | None = None,
    ) -> bool:
        """Request one deletion; ``False`` means the API server had no such Pod.

        When ``uid`` is given it is sent as the deletion precondition, so the API
        server itself refuses to delete a Pod whose identity changed after the
        controller read it. That check is privileged: a client-side comparison
        alone cannot close the window between the read and the delete.
        """
        body: dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            # The controller never waits for a cascaded dependent: an engine Pod
            # owns no child object that has to outlive it.
            "propagationPolicy": "Background",
        }
        if uid is not None:
            body["preconditions"] = {"uid": uid}
        if grace_period_seconds is not None:
            body["gracePeriodSeconds"] = max(0, int(grace_period_seconds))
        try:
            # A delete answers with the Pod or with a Status object, and a missing
            # Pod answers 404; only the request being accepted is reported here.
            self._send("DELETE", self._pod_path(name), body=body)
        except KubernetesApiError as error:
            if error.status_code == 404:
                return False
            raise
        return True

    def list_pods(self, *, label_selector: str | None = None) -> tuple[PodState, ...]:
        params = {"labelSelector": label_selector} if label_selector else None
        payload = self._send_json("GET", self._pods_path, params=params)
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise KubernetesApiError(200, "invalid Pod list")
        return tuple(_pod_state(item) for item in payload["items"])

    def patch_pod_annotations(self, name: str, annotations: Mapping[str, str]) -> PodState:
        existing = self.get_pod(name)
        if existing is None:
            raise KubernetesApiError(404, f"Pod {name} not found")
        if (
            existing.labels.get(APP_MANAGED_BY_LABEL) != MANAGED_BY_CONTROLLER_VALUE
            and existing.labels.get(_LEGACY_POD_MANAGED_BY_LABEL) != MANAGED_BY_CONTROLLER_VALUE
        ):
            raise KubernetesOwnershipError(
                f"refusing to patch Pod {name!r}: missing controller managed-by label"
            )
        payload = self._send_json(
            "PATCH",
            self._pod_path(name),
            body={"metadata": {"annotations": dict(annotations)}},
            headers=_MERGE_PATCH_HEADERS,
        )
        return _pod_state(payload)

    def get_config_map(self, name: str) -> ConfigMapState | None:
        payload = self._send_optional_json("GET", self._config_map_path(name))
        if payload is None:
            return None
        return _config_map_state(payload)

    def list_config_maps(self, *, label_selector: str | None = None) -> tuple[ConfigMapState, ...]:
        params = {"labelSelector": label_selector} if label_selector else None
        payload = self._send_json("GET", self._config_maps_path, params=params)
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise KubernetesApiError(200, "invalid ConfigMap list")
        return tuple(_config_map_state(item) for item in payload["items"])

    def create_config_map(self, manifest: Mapping[str, Any]) -> ConfigMapState:
        payload = self._send_json("POST", self._config_maps_path, body=dict(manifest))
        return _config_map_state(payload)

    def patch_config_map_annotations(
        self, name: str, annotations: Mapping[str, str]
    ) -> ConfigMapState:
        existing = self.get_config_map(name)
        if existing is None:
            raise KubernetesApiError(404, f"ConfigMap {name} not found")
        if existing.labels.get(APP_MANAGED_BY_LABEL) != MANAGED_BY_CONTROLLER_VALUE:
            raise KubernetesOwnershipError(
                f"refusing to patch ConfigMap {name!r}: missing "
                f"{APP_MANAGED_BY_LABEL}={MANAGED_BY_CONTROLLER_VALUE}"
            )
        payload = self._send_json(
            "PATCH",
            self._config_map_path(name),
            body={"metadata": {"annotations": dict(annotations)}},
            headers=_MERGE_PATCH_HEADERS,
        )
        return _config_map_state(payload)

    def delete_config_map(self, name: str, *, uid: str | None = None) -> bool:
        existing = self.get_config_map(name)
        if existing is None:
            return False
        if existing.labels.get(APP_MANAGED_BY_LABEL) != MANAGED_BY_CONTROLLER_VALUE:
            raise KubernetesOwnershipError(
                f"refusing to delete ConfigMap {name!r}: missing "
                f"{APP_MANAGED_BY_LABEL}={MANAGED_BY_CONTROLLER_VALUE}"
            )
        body: dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "propagationPolicy": "Background",
        }
        resolved_uid = uid or existing.uid
        if resolved_uid:
            body["preconditions"] = {"uid": resolved_uid}
        try:
            self._send("DELETE", self._config_map_path(name), body=body)
        except KubernetesApiError as error:
            if error.status_code == 404:
                return False
            raise
        return True

    @property
    def _pods_path(self) -> str:
        return f"/api/v1/namespaces/{self._namespace}/pods"

    def _pod_path(self, name: str) -> str:
        return f"{self._pods_path}/{name}"

    @property
    def _config_maps_path(self) -> str:
        return f"/api/v1/namespaces/{self._namespace}/configmaps"

    def _config_map_path(self, name: str) -> str:
        return f"{self._config_maps_path}/{name}"

    def _send(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> httpx.Response:
        """Send one request and raise for any error status."""
        try:
            if timeout_seconds is None:
                response = self._client.request(
                    method, path, json=body, params=params, headers=headers
                )
            else:
                response = asyncio.run(
                    self._request_within_timeout(
                        method,
                        path,
                        body,
                        params,
                        headers,
                        min(self._request_timeout_seconds, timeout_seconds),
                    )
                )
        except (TimeoutError, httpx.TimeoutException) as error:
            raise KubernetesRequestTimeoutError(
                f"kubernetes api request timed out: {type(error).__name__}"
            ) from error
        except httpx.HTTPError as error:
            raise KubernetesUnavailableError(
                f"kubernetes api request failed: {type(error).__name__}"
            ) from error
        if response.status_code >= 400:
            raise KubernetesApiError(response.status_code, _error_message(response))
        return response

    async def _request_within_timeout(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None,
        params: Mapping[str, str] | None,
        headers: Mapping[str, str] | None,
        timeout_seconds: float,
    ) -> httpx.Response:
        if timeout_seconds <= 0:
            raise TimeoutError
        # A phase timeout cannot bound a response that trickles data. The
        # action's remaining time covers the complete Kubernetes response.
        async with (
            asyncio.timeout(timeout_seconds),
            self._bounded_client() as client,
        ):
            return await client.request(method, path, json=body, params=params, headers=headers)

    def _bounded_client(self) -> httpx.AsyncClient:
        if self._injected_transport and self._bounded_transport is None:
            raise KubernetesUnavailableError(
                "bounded Kubernetes operations require async transport"
            )
        return httpx.AsyncClient(
            base_url=self._client.base_url,
            headers=self._client.headers,
            verify=self._verify,
            transport=self._bounded_transport,
            trust_env=False,
            timeout=None,
        )

    def _send_json(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> Any:
        response = self._send(
            method,
            path,
            body=body,
            params=params,
            headers=headers,
            timeout_seconds=timeout_seconds,
        )
        payload = _decode_json(response)
        if payload is None:
            raise KubernetesApiError(response.status_code, "response carried no object")
        return payload

    def _send_optional_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> Any:
        """Send one read-only request, mapping a missing resource to ``None``."""
        try:
            return self._send_json(method, path, params=params, timeout_seconds=timeout_seconds)
        except KubernetesApiError as error:
            if error.status_code == 404:
                return None
            raise


def _decode_json(response: httpx.Response) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError as error:
        raise KubernetesApiError(response.status_code, "response is not JSON") from error


def _error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(payload, dict) and isinstance(payload.get("message"), str):
        return str(payload["message"])[:200]
    return response.text[:200]


def engine_launch_digest(container: Mapping[str, Any]) -> str:
    """Bind the engine's arguments and environment without retaining their values."""
    launch = {key: container.get(key, []) for key in ("command", "args", "env", "envFrom")}
    data = json.dumps(launch, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _pod_state(payload: Any) -> PodState:
    """Project the pod fields the controller reasons about, refusing ambiguity."""
    if not isinstance(payload, dict):
        raise KubernetesApiError(200, "pod response is not an object")
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        raise KubernetesApiError(200, "pod response carries no metadata")
    name = metadata.get("name")
    uid = metadata.get("uid")
    if not isinstance(name, str) or not name:
        raise KubernetesApiError(200, "pod response carries no name")
    if not isinstance(uid, str) or not uid:
        # Every fencing decision is anchored on the UID; a pod without one cannot
        # be stopped safely later, so it is never treated as an observation.
        raise KubernetesApiError(200, "pod response carries no uid")
    status = payload.get("status")
    spec = payload.get("spec")
    engine = _engine_container(spec, "containers")
    engine_status = _engine_container(status, "containerStatuses")
    limits = _resource_limits(engine)
    applied = _resource_limits(engine_status)
    engine_state = engine_status.get("state")
    running = engine_state.get("running") if isinstance(engine_state, dict) else None
    return PodState(
        name=name,
        uid=uid,
        phase=str(status.get("phase", "")) if isinstance(status, dict) else "",
        labels=_string_map(metadata.get("labels")),
        annotations=_string_map(metadata.get("annotations")),
        ready=_is_ready(status),
        pod_ip=(
            status.get("podIP")
            if isinstance(status, dict) and isinstance(status.get("podIP"), str)
            else None
        ),
        image=_nonempty_string(engine.get("image")),
        image_id=_nonempty_string(engine_status.get("imageID")),
        exit_code=_exit_code(engine_status),
        deleting=bool(metadata.get("deletionTimestamp")),
        container_id=(
            _nonempty_string(engine_status.get("containerID"))
            if isinstance(running, dict)
            else None
        ),
        engine_launch_digest=engine_launch_digest(engine) if engine else None,
        container_started_at=(
            _nonempty_string(running.get("startedAt")) if isinstance(running, dict) else None
        ),
        node_name=_nonempty_string(spec.get("nodeName")) if isinstance(spec, dict) else None,
        engine_cpu_limit=_nonempty_string(limits.get("cpu")),
        engine_memory_limit=_nonempty_string(limits.get("memory")),
        applied_cpu_limit=_nonempty_string(applied.get("cpu")),
        applied_memory_limit=_nonempty_string(applied.get("memory")),
    )


def _config_map_state(payload: Any) -> ConfigMapState:
    if not isinstance(payload, dict):
        raise KubernetesApiError(200, "ConfigMap response is not an object")
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        raise KubernetesApiError(200, "ConfigMap response carries no metadata")
    name = metadata.get("name")
    uid = metadata.get("uid")
    if not isinstance(name, str) or not name:
        raise KubernetesApiError(200, "ConfigMap response carries no name")
    if not isinstance(uid, str) or not uid:
        raise KubernetesApiError(200, "ConfigMap response carries no uid")
    return ConfigMapState(
        name=name,
        uid=uid,
        labels=_string_map(metadata.get("labels")),
        annotations=_string_map(metadata.get("annotations")),
        data=_string_map(payload.get("data")),
        immutable=bool(payload.get("immutable", False)),
    )


def _resource_limits(container: dict[str, Any]) -> dict[str, Any]:
    resources = container.get("resources")
    limits = resources.get("limits") if isinstance(resources, dict) else None
    return limits if isinstance(limits, dict) else {}


def _pod_events(payload: Any, *, uid: str | None) -> tuple[PodEvent, ...]:
    """Project one event list, dropping every event that is not this Pod's."""
    if not isinstance(payload, dict):
        return ()
    items = payload.get("items")
    if not isinstance(items, list):
        return ()
    events = [event for item in items if (event := _pod_event(item)) is not None]
    if uid is None:
        return tuple(events)
    return tuple(event for event in events if event.involved_uid == uid)


def _pod_event(item: Any) -> PodEvent | None:
    """One event's classifying fields; an unattributable event is dropped."""
    if not isinstance(item, dict):
        return None
    reason = item.get("reason")
    event_type = item.get("type")
    involved = item.get("involvedObject")
    if not isinstance(reason, str) or not reason or not isinstance(event_type, str):
        return None
    # Without the involved object's UID the event cannot be attributed to one
    # Pod generation, and an unattributed failure reason is worse than none.
    involved_uid = involved.get("uid") if isinstance(involved, dict) else None
    if not isinstance(involved_uid, str) or not involved_uid:
        return None
    return PodEvent(reason=reason, event_type=event_type, involved_uid=involved_uid)


def _string_map(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(key): str(item) for key, item in value.items()}


def _is_ready(status: Any) -> bool:
    if not isinstance(status, dict):
        return False
    conditions = status.get("conditions")
    if not isinstance(conditions, list):
        return False
    return any(
        isinstance(condition, dict)
        and condition.get("type") == "Ready"
        and condition.get("status") == "True"
        for condition in conditions
    )


def _engine_container(document: Any, field: str) -> dict[str, Any]:
    containers = document.get(field) if isinstance(document, dict) else None
    if not isinstance(containers, list):
        return {}
    matches = [
        entry
        for entry in containers
        if isinstance(entry, dict) and entry.get("name") == ENGINE_CONTAINER_NAME
    ]
    return matches[0] if len(matches) == 1 else {}


def _nonempty_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _exit_code(engine_status: Mapping[str, Any]) -> int | None:
    state = engine_status.get("state")
    terminated = state.get("terminated") if isinstance(state, dict) else None
    code = terminated.get("exitCode") if isinstance(terminated, dict) else None
    return code if type(code) is int else None


def _read_service_account_token(path: Path) -> str:
    """Read the mounted credential; an absent mount is not a workable deployment."""
    try:
        token = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise KubernetesUnavailableError(
            "the controller has no mounted ServiceAccount token; run it as a pod "
            "with a ServiceAccount rather than mounting a kubeconfig"
        ) from error
    if not token:
        raise KubernetesUnavailableError("the mounted ServiceAccount token is empty")
    return token


def _ca_bundle(path: Path) -> ssl.SSLContext:
    """The cluster CA the API server's serving certificate is verified against."""
    try:
        return ssl.create_default_context(cafile=str(path))
    except (OSError, ssl.SSLError) as error:
        raise KubernetesUnavailableError(
            "the controller has no usable ServiceAccount CA bundle"
        ) from error


def _require_expected_service_account(token: str, settings: KubernetesApiSettings) -> None:
    """Refuse a credential that would not be the identity the Role grants.

    The API server answers ``403`` on the first write when the pod runs as another
    ServiceAccount, so a controller that cannot act would otherwise look healthy
    until an engine is needed.
    """
    subject = _token_subject(token)
    expected = f"system:serviceaccount:{settings.namespace}:{settings.service_account_name}"
    if subject != expected:
        raise KubernetesUnavailableError(
            "the mounted ServiceAccount credential belongs to "
            f"{subject or 'an unknown identity'}, not {expected}"
        )


def _token_subject(token: str) -> str | None:
    """The token's ``sub`` claim; the JWT signature is not re-verified locally."""
    parts = token.split(".")
    if len(parts) < 2:
        return None
    segment = parts[1]
    try:
        padded = segment + "=" * (-len(segment) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except binascii.Error, UnicodeDecodeError, ValueError:
        return None
    subject = payload.get("sub") if isinstance(payload, dict) else None
    return subject if isinstance(subject, str) and subject else None


def _in_cluster_api_server_url() -> str:
    """The service address every pod receives from the kubelet."""
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
    port = os.environ.get("KUBERNETES_SERVICE_PORT", str(DEFAULT_API_PORT))
    if not host:
        raise KubernetesUnavailableError(
            "KUBERNETES_SERVICE_HOST is not set; the Kubernetes driver only runs in-cluster"
        )
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return f"https://{authority}"
