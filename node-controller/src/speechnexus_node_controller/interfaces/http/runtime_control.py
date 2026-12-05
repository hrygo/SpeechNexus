"""``internal/runtime-control`` routes of the restricted node controller.

The routes only translate HTTP into the application service: node scope,
idempotency, generation/fencing and stop evidence stay in the domain and
application layers. Every route is scoped to this controller's own ``node_id``
and the service is synchronous (it inspects the local container daemon), so the
handlers run it in a worker thread instead of blocking the event loop.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response
from starlette.concurrency import run_in_threadpool

from speechnexus_node_controller.application.runtime_control import (
    NodeRuntimeControlService,
)
from speechnexus_node_controller.domain.intents import (
    RuntimeIntentNotFoundError,
    TargetNodeMismatchError,
)
from speechnexus_node_controller.domain.payloads import intent_response_payload
from speechnexus_node_controller.interfaces.http.schemas import (
    NodeReconcileRequestPayload,
    NodeReconcileResponse,
    RuntimeContinuityObservationResponse,
    RuntimeControlErrorResponse,
    RuntimeInstanceHeadResponse,
    RuntimeInstanceIntentRequestPayload,
    RuntimeInstanceIntentResponse,
    RuntimeQualificationObservationResponse,
    VerifiedNativeQualificationObservation,
)
from speechnexus_node_controller.interfaces.http.security import ComponentCredential

_REQUEST_ID_RESPONSE_HEADER = {
    "X-Request-ID": {
        "description": "Validated client request ID or a server-generated correlation ID.",
        "schema": {"type": "string"},
    }
}


def _error_response(description: str) -> dict[str, object]:
    return {
        "description": description,
        "headers": _REQUEST_ID_RESPONSE_HEADER,
        "model": RuntimeControlErrorResponse,
    }


def create_runtime_control_router(
    *,
    service: NodeRuntimeControlService,
    credential: ComponentCredential,
) -> APIRouter:
    """Build the runtime lifecycle routes for exactly one node controller."""
    router = APIRouter(tags=["runtime-control"])

    def require_own_node(node_id: str) -> None:
        if node_id != service.node_id:
            raise TargetNodeMismatchError(
                f"the request is addressed to node {node_id}, not {service.node_id}"
            )

    @router.post(
        "/internal/v1/nodes/{node_id}/instance-intents",
        operation_id="submitRuntimeInstanceIntent",
        summary="Submit an approved instance prepare or stop intent to a target host node",
        response_model=RuntimeInstanceIntentResponse,
        response_model_exclude_unset=True,
        dependencies=[Depends(credential)],
        responses={
            200: {"headers": _REQUEST_ID_RESPONSE_HEADER},
            401: _error_response("The per-node component credential is missing or invalid."),
            409: _error_response(
                "Stable conflict codes: `target_node_mismatch`, `stale_fencing_token`, "
                "`stale_instance_generation`, `gateway_drain_incomplete`, or `intent_conflict`."
            ),
            422: _error_response("The request failed schema or approved-template validation."),
            503: _error_response(
                "The node runtime did not let the controller complete or verify the action; "
                "the intent stays unresolved and is not reported as stopped."
            ),
        },
    )
    async def submit_runtime_instance_intent(
        node_id: str, payload: RuntimeInstanceIntentRequestPayload
    ) -> RuntimeInstanceIntentResponse:
        require_own_node(node_id)
        outcome = await run_in_threadpool(service.submit_intent, payload.to_domain())
        return RuntimeInstanceIntentResponse.model_validate(
            intent_response_payload(outcome.intent, idempotent_replay=outcome.idempotent_replay)
        )

    @router.get(
        "/internal/v1/nodes/{node_id}/instance-intents/{intent_id}",
        operation_id="getRuntimeInstanceIntent",
        summary=("Query observed container/process lifecycle state and verified stop evidence"),
        response_model=RuntimeInstanceIntentResponse,
        response_model_exclude_unset=True,
        response_model_exclude={"idempotent_replay"},
        dependencies=[Depends(credential)],
        responses={
            200: {"headers": _REQUEST_ID_RESPONSE_HEADER},
            401: _error_response("The per-node component credential is missing or invalid."),
            404: _error_response("No runtime instance intent with that identity is recorded here."),
            422: _error_response("The path failed identifier validation."),
        },
    )
    async def get_runtime_instance_intent(
        node_id: str, intent_id: str
    ) -> RuntimeInstanceIntentResponse:
        require_own_node(node_id)
        intent = await run_in_threadpool(service.get_intent, intent_id)
        if intent is None:
            raise RuntimeIntentNotFoundError(
                f"node {node_id} has no recorded runtime instance intent {intent_id}"
            )
        return RuntimeInstanceIntentResponse.model_validate(intent_response_payload(intent))

    @router.get(
        "/internal/v1/nodes/{node_id}/instance-intents/{intent_id}/qualification-observation",
        operation_id="getRuntimeQualificationObservation",
        summary="Read the same recorded runtime observation with private native evidence",
        response_model=RuntimeQualificationObservationResponse,
        response_model_exclude_unset=True,
        response_model_exclude={"idempotent_replay"},
        dependencies=[Depends(credential)],
        responses={
            200: {"headers": _REQUEST_ID_RESPONSE_HEADER},
            401: _error_response("The component credential is missing or invalid."),
            404: _error_response("No recorded runtime intent exists."),
            409: _error_response("The target node does not match this controller."),
            422: _error_response("The identity is invalid."),
        },
    )
    async def get_runtime_qualification_observation(
        node_id: str, intent_id: str
    ) -> RuntimeQualificationObservationResponse:
        require_own_node(node_id)
        intent = await run_in_threadpool(service.get_intent, intent_id)
        if intent is None:
            raise RuntimeIntentNotFoundError("No recorded runtime intent exists")
        return RuntimeQualificationObservationResponse.model_validate(
            intent_response_payload(intent, include_native=True)
        )

    @router.get(
        "/internal/v1/nodes/{node_id}/instance-intents/{intent_id}/continuity-observation",
        operation_id="getRuntimeContinuityObservation",
        summary="Verify live continuity of the managed speech process that originally became ready",
        response_model=RuntimeContinuityObservationResponse,
        response_model_exclude_unset=True,
        dependencies=[Depends(credential)],
        responses={
            200: {
                "headers": {
                    **_REQUEST_ID_RESPONSE_HEADER,
                    "Cache-Control": {"schema": {"type": "string", "const": "no-store"}},
                }
            },
            401: _error_response("The component credential is missing or invalid."),
            404: _error_response("No recorded runtime intent exists."),
            409: _error_response(
                "The target node or the current lifecycle head rejects the intent."
            ),
            422: _error_response("The identity is invalid."),
            503: _error_response("Live continuity could not be verified."),
        },
    )
    async def get_runtime_continuity_observation(
        node_id: str, intent_id: str, response: Response
    ) -> RuntimeContinuityObservationResponse:
        require_own_node(node_id)
        intent, verified_at, served_model = await run_in_threadpool(
            service.get_continuity_observation, intent_id
        )
        response.headers["Cache-Control"] = "no-store"
        return RuntimeContinuityObservationResponse(
            observation=VerifiedNativeQualificationObservation.model_validate(
                intent_response_payload(intent, include_native=True)
            ),
            proof_kind="vllm_native_model_directory_v1",
            served_model=served_model,
            verified_at=verified_at,
        )

    @router.get(
        "/internal/v1/nodes/{node_id}/instances/{instance_id}/head",
        operation_id="getInstanceHead",
        summary="Query the lifecycle head this node derived for one instance",
        response_model=RuntimeInstanceHeadResponse,
        response_model_exclude_unset=True,
        dependencies=[Depends(credential)],
        responses={
            200: {"headers": _REQUEST_ID_RESPONSE_HEADER},
            401: _error_response("The per-node component credential is missing or invalid."),
            409: _error_response("The target node does not match this controller."),
        },
    )
    async def get_instance_head(
        node_id: str,
        instance_id: Annotated[str, Path(min_length=1, max_length=200)],
    ) -> RuntimeInstanceHeadResponse:
        require_own_node(node_id)
        head = await run_in_threadpool(service.head, instance_id)
        return RuntimeInstanceHeadResponse(
            instance_id=head.instance_id,
            current_generation=head.current_generation,
            generation_high_water=head.generation_high_water,
            last_fencing_token=head.last_fencing_token,
            unresolved_prepare_intent_id=head.unresolved_prepare_intent_id,
            unresolved_stop_intent_id=head.unresolved_stop_intent_id,
            # Sorted so two reads of the same store answer the same document; the
            # domain keeps them as frozensets, which have no wire order.
            stopped_generations=sorted(head.stopped_generations),
            voided_generations=sorted(head.voided_generations),
        )

    @router.get(
        "/internal/v1/nodes/{node_id}/instances/{instance_id}/generations/"
        "{instance_generation}/verified-stop",
        operation_id="getVerifiedInstanceStop",
        summary="Query a checkpoint-backed stop fact for one instance generation",
        response_model=RuntimeInstanceIntentResponse,
        response_model_exclude_unset=True,
        response_model_exclude={"idempotent_replay"},
        dependencies=[Depends(credential)],
        responses={
            200: {"headers": _REQUEST_ID_RESPONSE_HEADER},
            401: _error_response("The per-node component credential is missing or invalid."),
            404: _error_response("No checkpoint-backed complete stop proof is available."),
            409: _error_response("The target node does not match this controller."),
            422: _error_response("The instance identity or generation is invalid."),
            503: _error_response(
                "The local proof store is unavailable, contradictory or ambiguous."
            ),
        },
    )
    async def get_verified_instance_stop(
        node_id: str,
        instance_id: str,
        instance_generation: Annotated[int, Path(ge=1, le=2**53 - 1)],
    ) -> RuntimeInstanceIntentResponse:
        require_own_node(node_id)
        intent = await run_in_threadpool(
            service.get_verified_stop, instance_id, instance_generation
        )
        return RuntimeInstanceIntentResponse.model_validate(intent_response_payload(intent))

    @router.post(
        "/internal/v1/nodes/{node_id}/reconcile",
        operation_id="reconcileNodeInstances",
        summary="Compare a diagnostic instance snapshot with persisted node facts",
        response_model=NodeReconcileResponse,
        dependencies=[Depends(credential)],
        responses={
            200: {"headers": _REQUEST_ID_RESPONSE_HEADER},
            401: _error_response("The per-node component credential is missing or invalid."),
            409: _error_response(
                "The target node or snapshot controller identity does not match this node."
            ),
            422: _error_response("The reconciliation snapshot failed schema validation."),
        },
    )
    async def reconcile_node_instances(
        node_id: str, payload: NodeReconcileRequestPayload
    ) -> NodeReconcileResponse:
        require_own_node(node_id)
        outcome = await run_in_threadpool(service.reconcile, payload.to_domain())
        return NodeReconcileResponse(
            node_id=outcome.node_id,
            accepted_at=outcome.accepted_at,
            quarantined_instance_ids=list(outcome.quarantined_instance_ids),
        )

    return router
