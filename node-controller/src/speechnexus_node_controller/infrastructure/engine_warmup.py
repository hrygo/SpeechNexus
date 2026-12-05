"""Read the approved warmup input and send one bounded request to a literal IP."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import stat
import time
from collections.abc import Callable
from ipaddress import ip_address
from typing import Final

import httpx

from speechnexus_node_controller.domain.templates import WarmupRequest

_MAX_WARMUP_BODY_BYTES: Final = 8 * 1024**2
logger = logging.getLogger(__name__)


def read_warmup_body(warmup: WarmupRequest) -> bytes | None:
    """Prove the bounded body from the same open file that supplied its bytes."""
    try:
        # ConfigMap projections use symlinks. Validate the opened target while
        # refusing devices and preventing a substituted FIFO from blocking open.
        fd = os.open(warmup.body_path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return None
            body = source.read(_MAX_WARMUP_BODY_BYTES + 1)
    except OSError:
        logger.warning("warmup body is unreadable")
        return None
    if not body or len(body) > _MAX_WARMUP_BODY_BYTES:
        return None
    if "sha256:" + hashlib.sha256(body).hexdigest() != warmup.body_sha256:
        logger.warning("warmup body does not match its approved digest")
        return None
    return body


def run_warmup(
    address: str,
    port: int,
    warmup: WarmupRequest,
    body: bytes,
    *,
    attempt: int,
    deadline: float,
    headers: dict[str, str] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> bool:
    """Require a complete, bounded HTTP 200 response before the caller's deadline."""
    try:
        literal = ip_address(address)
    except ValueError:
        return False
    host = f"[{literal}]" if literal.version == 6 else str(literal)
    started = monotonic()
    if deadline <= started:
        return False

    async def request() -> int | None:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        # One timer covers connect, response headers and the entire body.
        # Per-read inactivity timeouts cannot stop a peer that keeps trickling.
        async with asyncio.timeout(remaining):
            async with (
                httpx.AsyncClient(
                    trust_env=False,
                    follow_redirects=False,
                    timeout=remaining,
                ) as client,
                client.stream(
                    "POST",
                    f"http://{host}:{port}{warmup.path}",
                    content=body,
                    headers={
                        "Content-Type": warmup.content_type,
                        "Accept": "*/*",
                        "Accept-Encoding": "identity",
                        **(headers or {}),
                    },
                ) as response,
            ):
                if (
                    response.status_code != 200
                    or response.headers.get("content-encoding", "identity") != "identity"
                ):
                    return None
                total = 0
                async for chunk in response.aiter_bytes(4096):
                    total += len(chunk)
                    if total > warmup.max_response_bytes:
                        return None
                return total

    try:
        # The synchronous runtime ports are invoked from controller workers.
        total = asyncio.run(request())
    except TimeoutError, httpx.HTTPError:
        return False
    if total is None or monotonic() >= deadline:
        return False
    logger.info(
        "warmup attempt completed",
        extra={
            "attempt": attempt,
            "elapsed_ms": round((monotonic() - started) * 1000),
            "response_bytes": total,
        },
    )
    return True
