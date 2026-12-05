"""Authenticated read of the gateway's running native model hop."""

from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from speechnexus_contracts.execution import parse
from speechnexus_contracts.execution_models import RealtimeReadinessPool

from speechnexus_gateway.application.native_readiness_observation import NativeReadinessProbe
from speechnexus_gateway.interfaces.http.control_errors import control_response
from speechnexus_gateway.interfaces.http.control_schemas import wire_schema
from speechnexus_gateway.interfaces.http.control_security import ComponentCredential

_INSTANCE_ID_SCHEMA = wire_schema("Identifier")


def create_engine_readiness_router(
    *,
    credential: ComponentCredential,
    file_asr: NativeReadinessProbe | None = None,
    file_tts: NativeReadinessProbe | None,
    realtime: Mapping[RealtimeReadinessPool, tuple[NativeReadinessProbe, ...]],
) -> APIRouter:
    router = APIRouter(tags=["execution-control"], dependencies=[Depends(credential)])
    request_id = {"X-Request-ID": {"schema": {"type": "string"}}}
    errors: dict[int | str, dict[str, Any]] = {
        code: {
            "description": description,
            "headers": request_id,
            "content": {
                "application/json": {"schema": wire_schema("ExecutionControlErrorResponse")}
            },
        }
        for code, description in {
            401: "Invalid component credential.",
            503: "The configured worker or native model directory is unavailable.",
        }.items()
    }

    async def observe(
        probe: NativeReadinessProbe | None,
        running: Callable[[], bool],
        schema: Literal[
            "AsrReadinessObservation", "TtsReadinessObservation", "RealtimeReadinessObservation"
        ],
    ) -> JSONResponse:
        if probe is not None and running():
            evidence = await probe.observe()
            if evidence is not None and running():
                return JSONResponse(parse(schema, evidence), headers={"Cache-Control": "no-store"})
        unavailable = control_response(
            "control_store_unavailable",
            "The native readiness observation is unavailable.",
            503,
            "retry_transaction",
        )
        unavailable.headers["Cache-Control"] = "no-store"
        return unavailable

    @router.get(
        "/internal/v1/asr-readiness-observation",
        operation_id="getAsrReadinessObservation",
        summary="Verify the running file ASR gateway's native model directory hop",
        responses={
            200: {
                "description": "Fresh observation of this gateway's configured ASR engine hop.",
                "headers": {
                    **request_id,
                    "Cache-Control": {"required": True, "schema": {"const": "no-store"}},
                },
                "content": {"application/json": {"schema": wire_schema("AsrReadinessObservation")}},
            },
            **errors,
        },
    )
    async def get_asr_readiness_observation(
        request: Request,
        _request_id: Annotated[
            str | None, Header(alias="X-Request-ID", min_length=1, max_length=128)
        ] = None,
    ) -> JSONResponse:
        def running() -> bool:
            runtime = request.app.state.file_execution_runtime
            return runtime is not None and bool(runtime.running)

        return await observe(file_asr, running, "AsrReadinessObservation")

    @router.get(
        "/internal/v1/tts-readiness-observation",
        operation_id="getTtsReadinessObservation",
        summary="Verify the running file TTS gateway's native model directory hop",
        responses={
            200: {
                "description": "Fresh observation of this gateway's configured TTS engine hop.",
                "headers": {
                    **request_id,
                    "Cache-Control": {"required": True, "schema": {"const": "no-store"}},
                },
                "content": {"application/json": {"schema": wire_schema("TtsReadinessObservation")}},
            },
            **errors,
        },
    )
    async def get_tts_readiness_observation(
        request: Request,
        _request_id: Annotated[
            str | None, Header(alias="X-Request-ID", min_length=1, max_length=128)
        ] = None,
    ) -> JSONResponse:
        def running() -> bool:
            runtime = request.app.state.file_execution_runtime
            return runtime is not None and bool(runtime.running)

        return await observe(file_tts, running, "TtsReadinessObservation")

    @router.get(
        "/internal/v1/realtime-readiness-observation/{pool_id}",
        operation_id="getRealtimeReadinessObservation",
        summary="Verify one running realtime gateway lane's native model directory hop",
        responses={
            200: {
                "description": "Fresh observation of the selected realtime engine hop.",
                "headers": {
                    **request_id,
                    "Cache-Control": {"required": True, "schema": {"const": "no-store"}},
                },
                "content": {
                    "application/json": {"schema": wire_schema("RealtimeReadinessObservation")}
                },
            },
            422: {
                "description": "Invalid pool, instance selector, or correlation header.",
                "headers": request_id,
                "content": {
                    "application/json": {"schema": wire_schema("ExecutionControlErrorResponse")}
                },
            },
            **errors,
        },
    )
    async def get_realtime_readiness_observation(
        request: Request,
        pool_id: RealtimeReadinessPool,
        _request_id: Annotated[
            str | None, Header(alias="X-Request-ID", min_length=1, max_length=128)
        ] = None,
        instance_id: Annotated[
            str | None,
            Query(
                min_length=_INSTANCE_ID_SCHEMA["minLength"],
                max_length=_INSTANCE_ID_SCHEMA["maxLength"],
                pattern=_INSTANCE_ID_SCHEMA["pattern"],
            ),
        ] = None,
    ) -> JSONResponse:
        def running() -> bool:
            state = request.app.state
            processor_running = (
                bool(state.realtime_asr_processor_factories)
                if pool_id == "asr-realtime"
                else state.realtime_tts_processor is not None
            )
            worker = state.recovery_worker
            return (
                processor_running
                and state.realtime_stream_opening is not None
                and worker is not None
                and bool(worker.running)
            )

        candidates = [
            probe
            for probe in realtime.get(pool_id, ())
            if instance_id is None or probe.target.instance_id == instance_id
        ]
        selected = candidates[0] if len(candidates) == 1 else None
        return await observe(selected, running, "RealtimeReadinessObservation")

    return router
