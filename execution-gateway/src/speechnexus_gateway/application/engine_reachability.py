"""Periodic engine reachability: one settled fact an operator can read.

The gateway already knows the exact engine endpoint it will dial (the controlled
descriptor's address, port and generation identity). What it never says is whether
that endpoint answers right now: today an unreachable engine is only discovered by a
job that fails inside its own execution, which is indistinguishable from a slow engine
until the call times out.

This module turns that implicit knowledge into an explicit, periodically refreshed
fact:

* the probe dials the configured address only -- never a request-supplied or
  environment-supplied host -- and bounds itself, so a blackholed endpoint cannot
  wedge a worker;
* the last settled verdict is cached; readers answer from the cache and never block
  on a cold probe;
* the verdict is a *reported fact*, not a readiness gate: the gateway's readiness
  states whether it can serve its control plane, and an engine restart must not make
  abort/recovery look dead. The engine hop owns its own sentinel -- the checker's
  ``engine_reachability`` entry -- which reads the same fact from its own position;
* the fact names the endpoint and the generation identity it belongs to, so "the
  engine is unreachable" is a statement about one specific instance and generation, not a
  generic alarm.

The fact is *observation*, not authority: it does not admit work, release capacity or
claim that a specific execution failed. ``file_execution_worker`` keeps owning the
terminal judgement of a real call.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

logger = logging.getLogger(__name__)

DEFAULT_PROBE_INTERVAL_SECONDS = 10.0
DEFAULT_PROBE_TIMEOUT_SECONDS = 2.0
MAX_PROBE_INTERVAL_SECONDS = 300.0
MAX_PROBE_TIMEOUT_SECONDS = 60.0

_HEALTH_PATH = "/health"


class ReachableEndpoint(Protocol):
    """The configured target: an address, a port and the generation identity it belongs to."""

    @property
    def address(self) -> str: ...

    @property
    def port(self) -> int: ...


@dataclass(frozen=True, slots=True)
class EngineReachability:
    """What the last probe observed, plus the endpoint identity it observed."""

    reachable: bool
    address: str
    port: int
    observed_at_us: int
    consecutive_failures: int
    instance_id: str | None = None
    instance_generation: int | None = None
    gateway_id: str | None = None
    host_node_id: str | None = None
    last_error: str | None = None

    def as_json(self) -> dict[str, Any]:
        """The wire shape: no bearer token, no request body, no exception message."""

        return {
            "reachable": self.reachable,
            "address": self.address,
            "port": self.port,
            "observed_at_us": self.observed_at_us,
            "consecutive_failures": self.consecutive_failures,
            "instance_id": self.instance_id,
            "instance_generation": self.instance_generation,
            "gateway_id": self.gateway_id,
            "host_node_id": self.host_node_id,
            "last_error": self.last_error,
        }

    @property
    def target(self) -> str:
        """One stable sentence naming the endpoint and its generation."""

        generation = (
            "unrecorded"
            if self.instance_generation is None
            else f"generation {self.instance_generation}"
        )
        instance = self.instance_id or "unknown instance"
        return f"{instance} ({generation}) at {self.address}:{self.port}"


Probe = Callable[[], Awaitable[None]]


def _validate_bound(value: float, *, name: str, maximum: float) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or not 0.0 < value <= maximum:
        raise ValueError(f"invalid engine reachability {name}")
    return float(value)


class EngineReachabilityMonitor:
    """Cache one bounded health verdict per configured engine endpoint.

    ``name`` matches the checker entry the operators read, so the probe and the
    scheduled sentinel speak about the same hop instead of two opinions.
    """

    name = "engine_reachability"

    def __init__(
        self,
        endpoint: ReachableEndpoint,
        *,
        interval_seconds: float = DEFAULT_PROBE_INTERVAL_SECONDS,
        timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
        instance_id: str | None = None,
        instance_generation: int | None = None,
        generation_resolver: Callable[[], int | None] | None = None,
        gateway_id: str | None = None,
        host_node_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], int] = lambda: time.time_ns() // 1000,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._address = endpoint.address
        self._port = endpoint.port
        self._interval_seconds = _validate_bound(
            interval_seconds, name="probe interval", maximum=MAX_PROBE_INTERVAL_SECONDS
        )
        self._timeout_seconds = _validate_bound(
            timeout_seconds, name="probe timeout", maximum=MAX_PROBE_TIMEOUT_SECONDS
        )
        self._instance_id = instance_id
        self._instance_generation = instance_generation
        self._generation_resolver = generation_resolver
        self._gateway_id = gateway_id
        self._host_node_id = host_node_id
        self._clock = clock
        self._wall_clock = wall_clock
        self._transport = transport
        self._fact: EngineReachability | None = None
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    # --- reads ---------------------------------------------------------------

    @property
    def snapshot(self) -> EngineReachability | None:
        """The last settled verdict, or ``None`` when no probe has settled yet."""

        return self._fact

    def _resolved_generation(self) -> int | None:
        if self._generation_resolver is not None:
            try:
                projected = self._generation_resolver()
                if projected is not None:
                    return projected
            except Exception:
                return self._instance_generation
        return self._instance_generation

    def as_json(self) -> dict[str, Any]:
        fact = self._fact
        if fact is None:
            return {
                "status": "unobserved",
                "address": self._address,
                "port": self._port,
                "instance_id": self._instance_id,
                "instance_generation": self._resolved_generation(),
            }
        return {"status": "observed", **fact.as_json()}

    # --- the probe -----------------------------------------------------------

    async def probe_once(self) -> EngineReachability:
        """Dial the configured endpoint once and settle the fact.

        A failure records the exception *class*: the message can carry a URL, a
        header echo or a body fragment, and none of that belongs in a durable fact.
        """

        error: str | None = None
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds, transport=self._transport, trust_env=False
            ) as client:
                answer = await client.get(f"http://{self._address}:{self._port}{_HEALTH_PATH}")
            if answer.status_code != 200:
                error = f"http_status_{answer.status_code}"
        except asyncio.CancelledError:
            raise
        except Exception as failure:  # the class name is the fact
            error = type(failure).__name__
        previous = self._fact
        failures = (
            0 if error is None else (1 if previous is None else previous.consecutive_failures + 1)
        )
        current_generation = self._resolved_generation()
        fact = EngineReachability(
            reachable=error is None,
            address=self._address,
            port=self._port,
            observed_at_us=self._wall_clock(),
            consecutive_failures=failures,
            instance_id=self._instance_id,
            instance_generation=current_generation,
            gateway_id=self._gateway_id,
            host_node_id=self._host_node_id,
            last_error=error,
        )
        if previous is None or previous.reachable != fact.reachable:
            logger.log(
                logging.INFO if fact.reachable else logging.WARNING,
                "engine reachability changed",
                extra={
                    "probe": self.name,
                    "reachable": fact.reachable,
                    "instance_id": self._instance_id,
                    "instance_generation": self._instance_generation,
                    "last_error": error,
                },
            )
        self._fact = fact
        return fact

    # --- readiness port ------------------------------------------------------

    async def check(self) -> None:
        """Readiness answers from the settled fact; an unobserved engine is not ready."""

        fact = self._fact
        if fact is None:
            raise RuntimeError(f"{self.name} has not observed {self._address}:{self._port} yet")
        if not fact.reachable:
            raise RuntimeError(f"engine unreachable: {fact.target} ({fact.last_error})")

    # --- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Begin the periodic probe from the application loop during startup."""

        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def aclose(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        while True:
            async with self._lock:
                try:
                    await self.probe_once()
                except asyncio.CancelledError:
                    raise
                except Exception:  # a probe must never kill the loop
                    logger.exception("engine reachability probe raised", extra={"probe": self.name})
            await asyncio.sleep(self._interval_seconds)
