"""Authenticated observation of one installed TTS lane configuration."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from speechnexus_contracts.execution import parse

from speechnexus_gateway.application.tts_configuration_evidence import TtsConfigurationEvidence
from speechnexus_gateway.interfaces.http.control_errors import control_response
from speechnexus_gateway.interfaces.http.control_schemas import wire_schema
from speechnexus_gateway.interfaces.http.control_security import ComponentCredential


def create_tts_configuration_router(*, credential: ComponentCredential) -> APIRouter:
    router = APIRouter(tags=["execution-control"], dependencies=[Depends(credential)])
    headers = {"X-Request-ID": {"schema": {"type": "string"}}}
    errors: dict[int | str, dict[str, Any]] = {
        code: {
            "description": description,
            "headers": headers,
            "content": {
                "application/json": {"schema": wire_schema("ExecutionControlErrorResponse")}
            },
        }
        for code, description in {
            401: "Invalid component credential.",
            422: "Invalid or repeated pool selector, or invalid correlation header.",
            503: "The selected TTS lane configuration is unavailable.",
        }.items()
    }

    @router.get(
        "/internal/v1/tts-configuration-evidence",
        operation_id="getTtsConfigurationEvidence",
        summary="Read the loaded TTS configuration snapshot from the running gateway",
        responses={
            200: {
                "description": "Loaded configuration.",
                "headers": headers,
                "content": {
                    "application/json": {"schema": wire_schema("TtsConfigurationEvidence")}
                },
            },
            **errors,
        },
    )
    async def get_tts_configuration_evidence(
        request: Request,
        pool_id: Annotated[
            Literal["tts-batch", "tts-realtime"],
            Query(description="Select exactly one installed TTS lane."),
        ] = "tts-batch",
        _request_id: Annotated[
            str | None, Header(alias="X-Request-ID", min_length=1, max_length=128)
        ] = None,
    ) -> JSONResponse:
        if len(request.query_params.getlist("pool_id")) > 1:
            return control_response(
                "invalid_execution_request", "The control request is invalid.", 422
            )
        if pool_id == "tts-realtime":
            configuration = request.app.state.realtime_tts_configuration_evidence
            running = request.app.state.realtime_tts_processor is not None
        else:
            configuration = request.app.state.tts_configuration_evidence
            runtime = request.app.state.file_execution_runtime
            running = runtime is not None and runtime.running
        if not isinstance(configuration, TtsConfigurationEvidence) or not running:
            return control_response(
                "control_store_unavailable",
                "TTS configuration evidence is unavailable.",
                503,
                "retry_transaction",
            )
        return JSONResponse(parse("TtsConfigurationEvidence", configuration.observe()))

    return router
