"""Read and match the configured gateway's readiness evidence for a managed lane."""

from __future__ import annotations

import ssl
from collections.abc import Mapping
from ipaddress import ip_address
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from pydantic import SecretStr
from speechnexus_contracts.execution_models import (
    AsrReadinessObservation,
    RealtimeReadinessObservation,
    RealtimeReadinessPool,
    TtsReadinessObservation,
)

from speechnexus_backend.speech.domain.runtime_intents import RuntimeIntent
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
)

READINESS_PROOF_MAX_AGE_US = 30_000_000
GATEWAY_TOKEN_ENV = "SPEECHNEXUS_MANAGED_RENEWAL_GATEWAY_TOKEN"
_REALTIME_POOLS = frozenset(("asr-realtime", "tts-realtime"))


def is_managed_readiness_pool(pool_id: str) -> bool:
    return pool_id in {"asr-batch", "tts-batch"} or pool_id in _REALTIME_POOLS


def gateway_observation_matches(
    request: RuntimeIntent, served_model: str, evidence: Mapping[str, object]
) -> bool:
    binding = request.binding
    expected = {
        "pool_id": binding.pool_id,
        "target_node_id": binding.target_node_id,
        "gateway_id": binding.gateway_id,
        "instance_id": request.instance_id,
        "instance_generation": request.instance_generation,
        "binding_revision_id": binding.binding_revision_id,
        "served_model": served_model,
    }
    return all(evidence.get(field) == value for field, value in expected.items())


async def query_managed_readiness(
    gateway: GatewayExecutionClient, request: RuntimeIntent
) -> AsrReadinessObservation | RealtimeReadinessObservation | TtsReadinessObservation:
    pool_id = request.binding.pool_id
    if pool_id == "asr-batch":
        return await gateway.query_asr_readiness_observation()
    if pool_id == "tts-batch":
        return await gateway.query_tts_readiness_observation()
    if pool_id in _REALTIME_POOLS:
        return await gateway.query_realtime_readiness_observation(
            cast(RealtimeReadinessPool, pool_id), instance_id=request.instance_id
        )
    raise ValueError("The pool has no managed readiness observation")


def managed_gateway_client(url: str, ca_file: Path | None, token: str) -> GatewayExecutionClient:
    parsed = urlsplit(url)
    if (
        parsed.hostname is None
        or "%" in parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.port is None
        or not 0 < parsed.port <= 65535
    ):
        raise ValueError("Invalid managed readiness gateway endpoint")
    address = ip_address(parsed.hostname)
    if not (
        (address.is_loopback and parsed.scheme in {"http", "https"})
        or (
            parsed.scheme == "https"
            and address.is_private
            and not (address.is_unspecified or address.is_multicast or address.is_link_local)
        )
    ):
        raise ValueError("Remote managed readiness gateway requires HTTPS on a private literal IP")
    return GatewayExecutionClient(
        base_url=url,
        credential=SecretStr(token),
        timeout_seconds=6,
        max_retries=0,
        backoff_seconds=0,
        max_response_bytes=8192,
        ssl_context=ssl.create_default_context(cafile=ca_file),
    )
