from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect
from pydantic import SecretStr

from speechnexus_gateway.app import create_app
from speechnexus_gateway.interfaces.http.realtime_stream_socket import STREAM_PATH
from speechnexus_gateway.settings import Settings

_PROXY_SETTING = "SPEECHNEXUS_GATEWAY_REALTIME_TRUSTED_PROXY_IP"
_TOKEN = "synthetic-component-token"


@pytest.mark.parametrize(
    ("trusted_peer", "peer", "scheme", "forwarded", "query", "expected"),
    [
        (None, "192.0.2.1", "wss", (), "", 1013),
        (None, "127.0.0.1", "ws", ("https",), "", 1008),
        ("127.0.0.1", "127.0.0.1", "ws", ("https",), "", 1013),
        ("127.0.0.1", "127.0.0.2", "ws", ("https",), "", 1008),
        ("127.0.0.1", "127.0.0.1", "ws", (), "", 1008),
        ("127.0.0.1", "127.0.0.1", "ws", ("http",), "", 1008),
        ("127.0.0.1", "127.0.0.1", "ws", ("https", "https"), "", 1008),
        ("127.0.0.1", "127.0.0.1", "ws", ("https, http",), "", 1008),
        ("127.0.0.1", "127.0.0.1", "ws", ("https",), "?unexpected=1", 1008),
    ],
)
def test_gateway_realtime_stream_requires_a_secure_transport(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trusted_peer: str | None,
    peer: str,
    scheme: str,
    forwarded: tuple[str, ...],
    query: str,
    expected: int,
) -> None:
    if trusted_peer is None:
        monkeypatch.delenv(_PROXY_SETTING, raising=False)
    else:
        monkeypatch.setenv(_PROXY_SETTING, trusted_peer)
    settings = Settings(
        _env_file=None,
        control_database_url=SecretStr("postgresql://synthetic@localhost/unused"),
        component_token=SecretStr(_TOKEN),
        ingress_lock_directory=tmp_path,
        node_id="node-test",
        gateway_id="gateway-test",
    )
    # The ASGI app registers the real route. Avoid the DB lifespan so a secure,
    # authenticated handshake reaches the route's explicit unavailable close.
    client = TestClient(create_app(settings=settings), client=(peer, 18211))
    headers = [("authorization", f"Bearer {_TOKEN}")]
    headers.extend(("x-forwarded-proto", value) for value in forwarded)
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        client.websocket_connect(
            f"{scheme}://gateway.test{STREAM_PATH}{query}", headers=httpx.Headers(headers)
        ) as socket,
    ):
        socket.receive_text()
    assert closed.value.code == expected
