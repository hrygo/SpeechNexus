"""Console entry point for the speech and workbench backend roles (WS-2 S3.1)."""

from __future__ import annotations

import os
import sys

import uvicorn

from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.domain.realtime_sessions import REALTIME_PUBLIC_MAX_MESSAGE_BYTES
from speechnexus_backend.speech.infrastructure.tts_settlement_preflight import (
    SettlementPreflightUnavailableError,
)


def resolve_app_factory(process_role: str) -> str:
    """Resolve the ASGI factory import path for ``SPEECHNEXUS_PROCESS_ROLE``."""
    normalized = process_role.strip() or "api"
    if normalized in ("api", "speech-api"):
        return "speechnexus_backend.composition.transcription_runtime:create_app_from_env"
    if normalized == "realtime-gateway":
        return "speechnexus_backend.composition.realtime_gateway:create_app_from_env"
    if normalized == "workbench-api":
        return "speechnexus_backend.workbench.runtime:create_app_from_env"
    raise ValueError(
        f"Unsupported SPEECHNEXUS_PROCESS_ROLE={normalized!r} for HTTP/WebSocket server entry "
        "(expected 'api', 'speech-api', 'realtime-gateway', or 'workbench-api')"
    )


def _workbench_bind_options() -> tuple[str, int, str]:
    from speechnexus_backend.workbench.runtime_settings import WorkbenchSettings

    # Validate WorkbenchSettings upfront without constructing Speech Settings (which
    # requires speech-plane DSN and object-storage fields absent from workbench pods).
    WorkbenchSettings()
    host = os.environ.get("SPEECHNEXUS_HOST", "127.0.0.1").strip() or "127.0.0.1"
    raw_port = os.environ.get("SPEECHNEXUS_PORT", "8000").strip() or "8000"
    try:
        port = int(raw_port)
    except ValueError:
        raise ValueError(f"Invalid SPEECHNEXUS_PORT={raw_port!r}") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"SPEECHNEXUS_PORT out of range: {port}")
    log_level = os.environ.get("SPEECHNEXUS_LOG_LEVEL", "info").strip().lower() or "info"
    if log_level not in ("debug", "info", "warning", "error", "critical"):
        raise ValueError(f"Invalid SPEECHNEXUS_LOG_LEVEL={log_level!r}")
    return host, port, log_level


def main() -> None:
    raw_role = os.environ.get("SPEECHNEXUS_PROCESS_ROLE", "api").strip() or "api"
    try:
        target = resolve_app_factory(raw_role)
    except ValueError as error:
        print(f"FAIL: {error}", file=sys.stderr)
        raise SystemExit(1) from None

    if raw_role == "workbench-api":
        host, port, log_level = _workbench_bind_options()
        uvicorn.run(
            target,
            factory=True,
            host=host,
            port=port,
            log_level=log_level,
            proxy_headers=False,
            server_header=False,
        )
        return

    settings = Settings()
    try:
        uvicorn.run(
            target,
            factory=True,
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level,
            proxy_headers=False,
            server_header=False,
            ws="websockets-sansio",
            ws_max_size=REALTIME_PUBLIC_MAX_MESSAGE_BYTES,
        )
    except SettlementPreflightUnavailableError as refusal:
        print(f"FAIL: {refusal}", file=sys.stderr)
        raise SystemExit(1) from None
