"""Read-only ledger generation projector with 5s TTL and singleflight refresh (WS-4 / S2.1).

``LedgerGenerationProjector`` reads ``(current_generation, binding_revision_id)`` from
``runtime_instance_heads JOIN engine_instances`` through a read-only ``GenerationHeadReader``
port (backed in production by the unprivileged ``sn_gateway_query`` connection pool) and
derives Tier-2 ``vllm-api-key.v2`` credentials via ``TargetKeyRing``.

Authority boundary:
- Cache hits (TTL ``5.0s``) and ``pinned_generation_override`` govern ONLY read-only
  generation pre-filtering and outbound engine authentication headers.
- They NEVER weaken ``sn_gateway``'s write-transaction barrier in ``submit_sql.py``, which
  independently enforces ``gateway_binding_barrier``, ``runtime_readiness_voids``, and
  ``runtime_instance_heads`` under row locks before inserting any ``submit_intents`` row.
- When ``control_query`` is unreachable and an uncached or newer generation is requested,
  the reader raises ``SubmissionStoreUnavailableError`` (HTTP ``503``) and writes zero rows.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final, Protocol

from speechnexus_gateway.domain.submission import (
    InstanceGenerationMismatchError,
    InvalidExecutionRequestError,
)
from speechnexus_gateway.domain.target_credentials import (
    PinnedGenerationEntry,
    TargetKeyRing,
)

DEFAULT_PROJECTION_TTL_SECONDS: Final = 5.0
DEFAULT_MIN_REFRESH_INTERVAL_SECONDS: Final = 0.2


class StaleInstanceGenerationError(InstanceGenerationMismatchError):
    """Pre-filter rejection when ``requested_generation < current_generation``."""

    code: str = "stale_instance_generation"

    def __init__(
        self,
        *,
        instance_id: str,
        requested_generation: int,
        current_generation: int,
    ) -> None:
        super().__init__(
            f"stale_instance_generation: requested generation {requested_generation} "
            f"lags current generation {current_generation} for {instance_id}"
        )
        self.instance_id = instance_id
        self.requested_generation = requested_generation
        self.current_generation = current_generation


@dataclass(frozen=True, slots=True)
class LedgerGenerationHead:
    """Authoritative head tuple projected from ``runtime_instance_heads JOIN engine_instances``."""

    instance_id: str
    current_generation: int
    binding_revision_id: str


@dataclass(frozen=True, slots=True)
class ProjectedInstanceGeneration:
    """Resolved generation, binding revision, and outbound Bearer token(s) for one call."""

    instance_id: str
    instance_generation: int
    binding_revision_id: str
    bearer_token: str = field(repr=False)
    fallback_bearer_token: str | None = field(default=None, repr=False)
    pinned_override: bool = False


class GenerationHeadReader(Protocol):
    """Read-only port over ``runtime_instance_heads JOIN engine_instances``."""

    def read_head(self, instance_id: str) -> LedgerGenerationHead | None: ...


@dataclass(slots=True)
class _CachedHead:
    head: LedgerGenerationHead
    observed_at: float
    last_unadvanced_refresh_at: float | None = None


class LedgerGenerationProjector:
    """5s TTL cached generation projector with event-triggered singleflight refresh."""

    def __init__(
        self,
        *,
        reader: GenerationHeadReader,
        key_ring: TargetKeyRing,
        pinned_overrides: Mapping[str, PinnedGenerationEntry] | None = None,
        ttl_seconds: float = DEFAULT_PROJECTION_TTL_SECONDS,
        min_refresh_interval_seconds: float = DEFAULT_MIN_REFRESH_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0 or min_refresh_interval_seconds < 0:
            raise ValueError("projector TTL must be positive and refresh interval non-negative")
        self._reader = reader
        self._key_ring = key_ring
        self._pinned: dict[str, PinnedGenerationEntry] = dict(pinned_overrides or {})
        self._ttl_seconds = ttl_seconds
        self._min_refresh_interval_seconds = min_refresh_interval_seconds
        self._clock = clock
        self._condition = threading.Condition(threading.Lock())
        self._cache: dict[str, _CachedHead] = {}
        self._in_flight: set[str] = set()

    @property
    def key_ring(self) -> TargetKeyRing:
        return self._key_ring

    def has_pinned_override(self, instance_id: str) -> bool:
        return instance_id in self._pinned

    def has_credentials_for(self, instance_id: str) -> bool:
        pin = self._pinned.get(instance_id)
        if pin is not None and pin.bearer_token is not None:
            return True
        return self._key_ring.has_key_for(instance_id)

    def remember_previous_slot(self, instance_id: str, instance_generation: int) -> None:
        self._key_ring.remember_previous_slot(instance_id, instance_generation)

    def _build_projected(
        self,
        *,
        instance_id: str,
        instance_generation: int,
        binding_revision_id: str,
        static_token: str | None = None,
        pinned_override: bool = False,
    ) -> ProjectedInstanceGeneration:
        if static_token is not None:
            return ProjectedInstanceGeneration(
                instance_id=instance_id,
                instance_generation=instance_generation,
                binding_revision_id=binding_revision_id,
                bearer_token=static_token,
                fallback_bearer_token=None,
                pinned_override=pinned_override,
            )
        primary, fallback = self._key_ring.derive_tokens(
            instance_id,
            instance_generation=instance_generation,
            binding_revision_id=binding_revision_id,
        )
        return ProjectedInstanceGeneration(
            instance_id=instance_id,
            instance_generation=instance_generation,
            binding_revision_id=binding_revision_id,
            bearer_token=primary,
            fallback_bearer_token=fallback,
            pinned_override=pinned_override,
        )

    def _refresh_singleflight(
        self,
        instance_id: str,
        *,
        min_expected_generation: int | None = None,
    ) -> _CachedHead:
        with self._condition:
            while instance_id in self._in_flight:
                self._condition.wait()
                existing = self._cache.get(instance_id)
                now = self._clock()
                if (
                    existing is not None
                    and (now - existing.observed_at) < self._ttl_seconds
                    and (
                        min_expected_generation is None
                        or existing.head.current_generation >= min_expected_generation
                        or (
                            existing.last_unadvanced_refresh_at is not None
                            and (now - existing.last_unadvanced_refresh_at)
                            < self._min_refresh_interval_seconds
                        )
                    )
                ):
                    return existing
            previous = self._cache.get(instance_id)
            now = self._clock()
            if (
                min_expected_generation is not None
                and previous is not None
                and (now - previous.observed_at) < self._ttl_seconds
                and previous.head.current_generation < min_expected_generation
                and previous.last_unadvanced_refresh_at is not None
                and (now - previous.last_unadvanced_refresh_at) < self._min_refresh_interval_seconds
            ):
                return previous
            self._in_flight.add(instance_id)

        try:
            head = self._reader.read_head(instance_id)
        except BaseException:
            with self._condition:
                self._in_flight.discard(instance_id)
                self._condition.notify_all()
            raise

        with self._condition:
            self._in_flight.discard(instance_id)
            observed_at = self._clock()
            if head is None:
                self._cache.pop(instance_id, None)
                self._condition.notify_all()
                raise InstanceGenerationMismatchError(
                    f"no active instance generation head exists for {instance_id}"
                )
            unadvanced_at: float | None = None
            if (
                min_expected_generation is not None
                and head.current_generation < min_expected_generation
            ):
                unadvanced_at = observed_at
            entry = _CachedHead(
                head=head,
                observed_at=observed_at,
                last_unadvanced_refresh_at=unadvanced_at,
            )
            self._cache[instance_id] = entry
            self._condition.notify_all()
            return entry

    def project_current(
        self, instance_id: str, *, force_refresh: bool = False
    ) -> ProjectedInstanceGeneration:
        """Project the current active generation and outbound token for probes/evidence."""
        pin = self._pinned.get(instance_id)
        if pin is not None:
            return self._build_projected(
                instance_id=instance_id,
                instance_generation=pin.instance_generation,
                binding_revision_id=pin.binding_revision_id,
                static_token=pin.bearer_token,
                pinned_override=True,
            )
        if not force_refresh:
            with self._condition:
                cached = self._cache.get(instance_id)
                if cached is not None and (self._clock() - cached.observed_at) < self._ttl_seconds:
                    head = cached.head
                    return self._build_projected(
                        instance_id=instance_id,
                        instance_generation=head.current_generation,
                        binding_revision_id=head.binding_revision_id,
                    )
        refreshed = self._refresh_singleflight(instance_id)
        return self._build_projected(
            instance_id=instance_id,
            instance_generation=refreshed.head.current_generation,
            binding_revision_id=refreshed.head.binding_revision_id,
        )

    def verify_and_project(
        self,
        instance_id: str,
        *,
        requested_generation: int,
        requested_binding_revision_id: str | None = None,
    ) -> ProjectedInstanceGeneration:
        """Pre-filter ``requested_generation`` against the projected head and return auth."""
        pin = self._pinned.get(instance_id)
        if pin is not None:
            if requested_generation < pin.instance_generation:
                raise StaleInstanceGenerationError(
                    instance_id=instance_id,
                    requested_generation=requested_generation,
                    current_generation=pin.instance_generation,
                )
            if requested_generation > pin.instance_generation:
                raise InstanceGenerationMismatchError(
                    f"requested generation {requested_generation} leads pinned generation "
                    f"{pin.instance_generation} for {instance_id}"
                )
            if (
                requested_binding_revision_id is not None
                and requested_binding_revision_id != pin.binding_revision_id
            ):
                raise InvalidExecutionRequestError(
                    "submit binding_revision_id disagrees with pinned generation override"
                )
            return self._build_projected(
                instance_id=instance_id,
                instance_generation=pin.instance_generation,
                binding_revision_id=pin.binding_revision_id,
                static_token=pin.bearer_token,
                pinned_override=True,
            )

        head: LedgerGenerationHead | None = None
        with self._condition:
            cached = self._cache.get(instance_id)
            now = self._clock()
            if cached is not None and (now - cached.observed_at) < self._ttl_seconds:
                if requested_generation < cached.head.current_generation:
                    raise StaleInstanceGenerationError(
                        instance_id=instance_id,
                        requested_generation=requested_generation,
                        current_generation=cached.head.current_generation,
                    )
                if requested_generation == cached.head.current_generation:
                    head = cached.head
                elif (
                    cached.last_unadvanced_refresh_at is not None
                    and (now - cached.last_unadvanced_refresh_at)
                    < self._min_refresh_interval_seconds
                ):
                    raise InstanceGenerationMismatchError(
                        f"requested generation {requested_generation} leads current generation "
                        f"{cached.head.current_generation} for {instance_id}"
                    )

        if head is None:
            refreshed = self._refresh_singleflight(
                instance_id,
                min_expected_generation=requested_generation,
            )
            head = refreshed.head

        if requested_generation < head.current_generation:
            raise StaleInstanceGenerationError(
                instance_id=instance_id,
                requested_generation=requested_generation,
                current_generation=head.current_generation,
            )
        if requested_generation > head.current_generation:
            raise InstanceGenerationMismatchError(
                f"requested generation {requested_generation} leads current generation "
                f"{head.current_generation} for {instance_id}"
            )
        if (
            requested_binding_revision_id is not None
            and requested_binding_revision_id != head.binding_revision_id
        ):
            raise InvalidExecutionRequestError(
                "submit binding_revision_id disagrees with projected instance generation head"
            )
        return self._build_projected(
            instance_id=instance_id,
            instance_generation=head.current_generation,
            binding_revision_id=head.binding_revision_id,
        )
