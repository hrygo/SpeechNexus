"""Check the approved native speech model through a bounded authenticated read."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from email import policy
from email.parser import BytesParser
from ipaddress import ip_address
from typing import Final

import httpx

from speechnexus_node_controller.domain.ports import NATIVE_SERVED_MODEL_PATTERN
from speechnexus_node_controller.domain.templates import (
    ApprovedRuntimeTemplate,
    EngineAuthKind,
    WarmupRequest,
)
from speechnexus_node_controller.infrastructure.engine_warmup import read_warmup_body

_MAX_DIRECTORY_BYTES: Final = 64 * 1024


def _json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _nonfinite(value: str) -> object:
    raise ValueError("invalid JSON constant")


def _decode(body: bytes) -> object:
    return json.loads(
        body.decode("utf-8"), object_pairs_hook=_json_object, parse_constant=_nonfinite
    )


def asr_warmup_model(content_type: str, body: bytes) -> str | None:
    """Resolve the model from the same approved multipart input sent to the engine."""
    try:
        form = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + body
        )
        if (
            form.defects
            or form.get_content_type() != "multipart/form-data"
            or not form.is_multipart()
        ):
            return None
        fields: dict[str, bytes] = {}
        for part in form.iter_parts():
            field = part.get_param("name", header="content-disposition")
            value = part.get_payload(decode=True)
            if (
                part.defects
                or part.get_content_disposition() != "form-data"
                or not isinstance(field, str)
                or field in fields
                or not isinstance(value, bytes)
                or (field == "file" and not part.get_filename())
            ):
                return None
            fields[field] = value
        model = fields.get("model", b"").decode("ascii")
        if fields.get("file") and re.fullmatch(NATIVE_SERVED_MODEL_PATTERN, model):
            return model
    except UnicodeError, RecursionError:
        return None
    return None


def _approved_model(warmup: WarmupRequest, body: bytes) -> str | None:
    if warmup.path == "/v1/audio/transcriptions":
        return asr_warmup_model(warmup.content_type, body)
    if warmup.path != "/v1/audio/speech" or warmup.content_type != "application/json":
        return None
    request = _decode(body)
    model = request.get("model") if isinstance(request, dict) else None
    return (
        model
        if isinstance(model, str) and re.fullmatch(NATIVE_SERVED_MODEL_PATTERN, model)
        else None
    )


def probe_model_directory(
    address: str,
    port: int,
    template: ApprovedRuntimeTemplate,
    authorization: str,
    *,
    deadline: float,
    monotonic: Callable[[], float] = time.monotonic,
) -> str | None:
    """Return the exact approved warmup alias matched at a literal endpoint."""
    warmup = template.readiness.warmup
    if (
        template.engine_auth not in {EngineAuthKind.VLLM_API_KEY_V1, EngineAuthKind.VLLM_API_KEY_V2}
        or warmup is None
        or not authorization.startswith("Bearer ")
        or len(authorization) <= len("Bearer ")
        or not 0 < port <= 65535
        or deadline <= monotonic()
    ):
        return None
    body = read_warmup_body(warmup)
    if body is None:
        return None
    try:
        model = _approved_model(warmup, body)
        if model is None or "%" in address:
            return None
        literal = ip_address(address)
        host = f"[{literal}]" if literal.version == 6 else str(literal)
        directory = asyncio.run(
            _read_directory(
                f"http://{host}:{port}/v1/models", authorization, deadline - monotonic()
            )
        )
        if (
            deadline <= monotonic()
            or not isinstance(directory, dict)
            or directory.get("object") != "list"
            or not isinstance(items := directory.get("data"), list)
        ):
            return None
        for item in items:
            if isinstance(item, dict) and item.get("object") == "model":
                candidate = item.get("id")
                if isinstance(candidate, str) and candidate == model:
                    return candidate
    except ValueError, RecursionError, TimeoutError, httpx.HTTPError:
        return None
    return None


async def _read_directory(url: str, authorization: str, remaining: float) -> object:
    if remaining <= 0:
        raise TimeoutError
    async with (
        asyncio.timeout(remaining),
        httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=remaining) as client,
        client.stream(
            "GET",
            url,
            headers={
                "Authorization": authorization,
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Cache-Control": "no-cache",
            },
        ) as response,
    ):
        if (
            response.status_code != 200
            or response.headers.get("content-encoding", "identity") != "identity"
            or response.headers.get("content-type", "").split(";", 1)[0] != "application/json"
        ):
            return None
        body = bytearray()
        async for chunk in response.aiter_bytes(4096):
            body.extend(chunk)
            if len(body) > _MAX_DIRECTORY_BYTES:
                return None
        return _decode(bytes(body))
