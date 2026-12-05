"""Recognize TLS terminated by an explicitly configured direct realtime proxy."""

from ipaddress import ip_address

from starlette.types import ASGIApp, Receive, Scope, Send

from speechnexus_backend.speech.interfaces.http.realtime_sessions import REALTIME_STREAM_PATH


class RealtimeIngress:
    def __init__(self, app: ASGIApp, *, proxy_ips: tuple[str, ...]) -> None:
        self._app = app
        self._proxy_ips = frozenset(ip_address(ip) for ip in proxy_ips)

    def _is_direct_proxy(self, scope: Scope) -> bool:
        if (peer := scope.get("client")) is None:
            return False
        try:
            return ip_address(peer[0]) in self._proxy_ips
        except ValueError:
            return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "websocket"
            and scope["path"] == REALTIME_STREAM_PATH
            and scope["scheme"] == "ws"
            and self._is_direct_proxy(scope)
            and [value for name, value in scope["headers"] if name == b"x-forwarded-proto"]
            == [b"https"]
        ):
            scope = {**scope, "scheme": "wss"}
        await self._app(scope, receive, send)
