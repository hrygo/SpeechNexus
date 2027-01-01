"""Verify the serving gateway's authenticated native model directory."""

import asyncio
import json

import httpx

from speechnexus_gateway.infrastructure.private_engine_endpoint import PrivateEngineEndpoint
from speechnexus_gateway.infrastructure.vllm_tts import VllmTtsEndpoint, VllmTtsSynthesizer
from speechnexus_gateway.private_deployment import nonfinite, unique_pairs

_MODEL_DIRECTORY_TIMEOUT_SECONDS = 2.0
_MAX_MODEL_DIRECTORY_BYTES = 64 * 1024


async def probe_model_directory(endpoint: PrivateEngineEndpoint) -> bool:
    """Use the processor's native credential without starting a speech operation."""
    timeout = _MODEL_DIRECTORY_TIMEOUT_SECONDS
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Cache-Control": "no-cache, no-store",
    }
    try:
        primary_token, fallback_token, projected_gen = endpoint.resolve_outbound_auth(
            use_context=False
        )
        if primary_token is None:
            return False
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(
                base_url=endpoint.base_url,
                trust_env=False,
                follow_redirects=False,
                timeout=timeout,
            ) as client,
        ):
            async with client.stream("GET", "/v1/models", headers=headers) as anonymous:
                if anonymous.status_code not in (401, 403):
                    return False
            client.cookies.clear()
            headers["Authorization"] = f"Bearer {primary_token}"
            async with client.stream("GET", "/v1/models", headers=headers) as response:
                if response.status_code in (401, 403) and fallback_token is not None:
                    fallback_ok = False
                else:
                    return await _directory_contains_model(response, endpoint.served_model)
            if not fallback_ok and fallback_token is not None:
                client.cookies.clear()
                headers["Authorization"] = f"Bearer {fallback_token}"
                async with client.stream("GET", "/v1/models", headers=headers) as fallback_resp:
                    ok = await _directory_contains_model(fallback_resp, endpoint.served_model)
                    if ok:
                        endpoint.remember_previous_slot(projected_gen)
                    return ok
            return False
    except Exception:
        return False


async def probe_realtime_tts_readiness(endpoint: VllmTtsEndpoint) -> bool:
    """Check the authenticated directory and the retirement route of the same generation."""
    directory, retirement = await asyncio.gather(
        probe_model_directory(endpoint), VllmTtsSynthesizer(endpoint).probe_realtime_retirement()
    )
    return directory and retirement


async def _directory_contains_model(response: httpx.Response, served_model: str) -> bool:
    if (
        response.status_code != 200
        or response.headers.get("content-encoding", "identity") != "identity"
        or response.headers.get("content-type", "").split(";", 1)[0] != "application/json"
    ):
        return False
    body = bytearray()
    async for chunk in response.aiter_bytes(4096):
        body.extend(chunk)
        if len(body) > _MAX_MODEL_DIRECTORY_BYTES:
            return False
    directory = json.loads(
        body.decode("utf-8"), object_pairs_hook=unique_pairs, parse_constant=nonfinite
    )
    return (
        isinstance(directory, dict)
        and directory.get("object") == "list"
        and isinstance(models := directory.get("data"), list)
        and any(
            isinstance(model, dict)
            and model.get("object") == "model"
            and model.get("id") == served_model
            for model in models
        )
    )
