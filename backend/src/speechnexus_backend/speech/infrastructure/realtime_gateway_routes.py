"""Private HTTPS destinations for the Gateway and host pairs pinned in the ledger."""

import json
import ssl
from dataclasses import dataclass
from pathlib import Path

from pydantic import AnyHttpUrl, SecretStr

from speechnexus_backend.speech.domain.gateway_origin import gateway_origin
from speechnexus_backend.speech.domain.runtime_intents import identifier
from speechnexus_backend.speech.infrastructure.transcription_recipe import nonfinite, unique_pairs

GATEWAY_ROUTES_KEY = "SPEECHNEXUS_REALTIME_GATEWAY_ROUTES"
REALTIME_GATEWAY_CA_FILE_KEY = "SPEECHNEXUS_REALTIME_GATEWAY_CA_FILE"
_MAX_ROUTE_BYTES = 65_536
_MAX_ROUTES = 16


@dataclass(frozen=True, slots=True, kw_only=True)
class RealtimeGatewayRoute:
    gateway_id: str
    host_node_id: str
    origin: str
    credential: SecretStr

    @property
    def placement(self) -> tuple[str, str]:
        return self.gateway_id, self.host_node_id


def parse_realtime_gateway_routes(value: SecretStr) -> tuple[RealtimeGatewayRoute, ...]:
    try:
        raw = value.get_secret_value()
        if not 0 < len(raw.encode("utf-8")) <= _MAX_ROUTE_BYTES:
            raise ValueError
        records = json.loads(raw, object_pairs_hook=unique_pairs, parse_constant=nonfinite)
        if not isinstance(records, list) or not 1 <= len(records) <= _MAX_ROUTES:
            raise ValueError
        routes: list[RealtimeGatewayRoute] = []
        placements: set[tuple[str, str]] = set()
        destinations: set[tuple[str, int]] = set()
        for record in records:
            if (
                not isinstance(record, dict)
                or record.keys() != {"gateway_id", "host_node_id", "origin", "credential"}
                or not all(isinstance(item, str) for item in record.values())
            ):
                raise ValueError
            gateway_id, host_node_id = record["gateway_id"], record["host_node_id"]
            identifier(gateway_id)
            identifier(host_node_id)
            origin, _ = gateway_origin(record["origin"], label=GATEWAY_ROUTES_KEY)
            # Use the same normalized origin for API prepares, WSS and cleanup.
            origin, parsed = gateway_origin(str(AnyHttpUrl(origin)), label=GATEWAY_ROUTES_KEY)
            credential = record["credential"]
            if (
                parsed.scheme != "https"
                or parsed.hostname is None
                or parsed.port == 0
                or not credential.isascii()
                or not credential.isprintable()
                or not credential.strip()
                or credential != credential.strip()
            ):
                raise ValueError
            route = RealtimeGatewayRoute(
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                origin=origin,
                credential=SecretStr(credential),
            )
            destination = (parsed.hostname, parsed.port or 443)
            if route.placement in placements or destination in destinations:
                raise ValueError
            routes.append(route)
            placements.add(route.placement)
            destinations.add(destination)
        return tuple(routes)
    except ValueError, TypeError, RecursionError:
        raise ValueError(
            f"{GATEWAY_ROUTES_KEY} requires a bounded list of distinct Gateway and host pairs, "
            "unique HTTPS origins and component credentials"
        ) from None


def realtime_gateway_tls(ca_file: Path | None) -> ssl.SSLContext:
    try:
        return ssl.create_default_context(cafile=ca_file)
    except OSError:
        raise ValueError(f"{REALTIME_GATEWAY_CA_FILE_KEY} is unreadable or invalid") from None
