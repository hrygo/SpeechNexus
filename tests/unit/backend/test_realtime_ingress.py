"""Only the trusted direct TLS hop can project a public realtime socket as WSS."""

from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import uvicorn
from fastapi import WebSocket
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.testclient import WebSocketDenialResponse

from speechnexus_backend import main
from speechnexus_backend.composition.app import create_app
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.realtime_public_stream import RealtimePublicStream
from speechnexus_backend.speech.domain.realtime_sessions import (
    REALTIME_PUBLIC_MAX_MESSAGE_BYTES,
    SessionNotFoundError,
)
from tests.unit.backend.test_health import _settings


def test_api_console_enforces_the_admitted_websocket_message_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = Mock()
    monkeypatch.setattr(main, "Settings", _settings)
    monkeypatch.setattr(uvicorn, "run", launch)
    main.main()
    assert launch.call_args.kwargs["ws"] == "websockets-sansio"
    assert launch.call_args.kwargs["ws_max_size"] == REALTIME_PUBLIC_MAX_MESSAGE_BYTES
    assert launch.call_args.kwargs["proxy_headers"] is False


@pytest.mark.parametrize("invalid", ["*", "192.0.2.0/24", "localhost", "::", "fe80::1%en0"])
def test_proxy_settings_accept_only_exact_direct_peer_ips(invalid: str) -> None:
    with pytest.raises(ValidationError, match="SPEECHNEXUS_REALTIME_PUBLIC_TRUSTED_PROXY_IPS"):
        Settings(**(_settings().model_dump() | {"realtime_public_trusted_proxy_ips": (invalid,)}))


@pytest.mark.parametrize(
    ("peer", "headers", "status"),
    [
        ("192.0.2.1", [("x-forwarded-proto", "https")], 404),
        ("192.0.2.2", [("x-forwarded-proto", "https"), ("x-forwarded-for", "192.0.2.1")], 403),
        ("192.0.2.1", [("x-forwarded-proto", "http")], 403),
        ("192.0.2.1", [("x-forwarded-proto", "https"), ("x-forwarded-proto", "https")], 403),
        ("192.0.2.1", [("x-forwarded-proto", "https,http")], 403),
        ("192.0.2.1", [], 403),
    ],
)
def test_only_the_trusted_tls_proxy_reaches_the_realtime_application(
    peer: str, headers: list[tuple[str, str]], status: int
) -> None:
    settings = Settings(
        **(_settings().model_dump() | {"realtime_public_trusted_proxy_ips": ("192.0.2.1",)})
    )
    service = Mock(spec=RealtimePublicStream)
    service.session = AsyncMock(side_effect=SessionNotFoundError)
    app = create_app(settings=settings, realtime_public_stream=service)
    client = TestClient(app, base_url="http://localhost", client=(peer, 40000))

    with (
        pytest.raises(WebSocketDenialResponse) as denied,
        client.websocket_connect(
            "ws://localhost/v1/realtime?session_id=sess_unknown", headers=httpx.Headers(headers)
        ),
    ):
        pytest.fail("An unknown session must be refused before WebSocket upgrade")

    assert denied.value.status_code == status
    if status == 404:
        service.session.assert_awaited_once_with("sess_unknown")
    else:
        service.session.assert_not_awaited()


def test_trusted_proxy_does_not_rewrite_another_socket_scheme_or_peer() -> None:
    settings = Settings(
        **(_settings().model_dump() | {"realtime_public_trusted_proxy_ips": ("192.0.2.1",)})
    )
    app = create_app(settings=settings)

    @app.websocket("/other")
    async def other(socket: WebSocket) -> None:
        await socket.accept()
        await socket.send_json({"scheme": socket.scope["scheme"], "peer": socket.scope["client"]})

    client = TestClient(app, base_url="http://localhost", client=("192.0.2.1", 40000))
    with client.websocket_connect(
        "ws://localhost/other",
        headers={"x-forwarded-proto": "https", "x-forwarded-for": "192.0.2.2"},
    ) as socket:
        assert socket.receive_json() == {"scheme": "ws", "peer": ["192.0.2.1", 40000]}
