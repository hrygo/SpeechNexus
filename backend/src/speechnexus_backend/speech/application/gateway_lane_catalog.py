"""Multi-lane execution gateway catalog merging file ASR, file TTS, and realtime lanes (WS-2 S3.1).

Replaces split API Deployments caused by mutually exclusive single-gateway fields.
Every configured lane ``origin`` is validated at construction time through
``speech.domain.gateway_origin.require_safe_gateway_origin`` so any non-loopback
plain HTTP origin not listed verbatim in
``SPEECHNEXUS_EXECUTION_GATEWAY_ALLOW_PLAINTEXT_ORIGIN`` is refused immediately.
"""

from __future__ import annotations

import json
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import SecretStr

from speechnexus_backend.speech.domain.gateway_origin import require_safe_gateway_origin
from speechnexus_backend.speech.domain.runtime_intents import identifier

GATEWAY_LANE_CATALOG_KEY = "SPEECHNEXUS_GATEWAY_LANE_CATALOG_FILE"
_CREDENTIAL_ENV_KEY = "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"
_MAX_CATALOG_BYTES = 65_536
_MAX_REALTIME_ROUTES = 16
_ALLOWED_LANES = frozenset({"asr_file", "tts_file", "realtime_stream"})


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError(f"{GATEWAY_LANE_CATALOG_KEY} contains duplicate JSON keys")
    return obj


def _reject_nonfinite(token: str) -> Any:
    raise ValueError(f"{GATEWAY_LANE_CATALOG_KEY} contains non-finite number {token!r}")


def _validate_component_token(raw: str, *, context: str) -> SecretStr:
    if (
        not raw.isascii()
        or not raw.isprintable()
        or not raw.strip()
        or raw != raw.strip()
        or len(raw) > 4096
    ):
        raise ValueError(f"{context} requires a valid {_CREDENTIAL_ENV_KEY} token")
    return SecretStr(raw)


@dataclass(frozen=True, slots=True)
class AsrFileLane:
    """Synchronous / file ASR execution gateway lane."""

    origin: str


@dataclass(frozen=True, slots=True)
class TtsFileLane:
    """Synchronous / file TTS execution gateway lane (optional shared realtime slot)."""

    origin: str
    shared_realtime_slot: bool = False


@dataclass(frozen=True, slots=True)
class RealtimeStreamRouteSpec:
    """Placement-pinned realtime gateway destination in ``realtime_stream.routes``."""

    gateway_id: str
    host_node_id: str
    origin: str
    credential: SecretStr | None = None

    @property
    def placement(self) -> tuple[str, str]:
        return (self.gateway_id, self.host_node_id)


@dataclass(frozen=True, slots=True)
class RealtimeStreamLane:
    """Realtime stream gateway lane (single origin or placement-keyed route table)."""

    origin: str | None = None
    routes: tuple[RealtimeStreamRouteSpec, ...] = ()

    def __post_init__(self) -> None:
        if (self.origin is None) == (len(self.routes) == 0):
            raise ValueError(
                f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream must declare either "
                "'origin' or non-empty 'routes', not both"
            )


@dataclass(frozen=True, slots=True)
class GatewayLaneCatalog:
    """Validated multi-lane gateway catalog."""

    asr_file: AsrFileLane | None = None
    tts_file: TtsFileLane | None = None
    realtime_stream: RealtimeStreamLane | None = None
    allow_plaintext_origin: str | None = None

    def __post_init__(self) -> None:
        if self.asr_file is None and self.tts_file is None and self.realtime_stream is None:
            raise ValueError(f"{GATEWAY_LANE_CATALOG_KEY} must declare at least one lane")
        if self.asr_file is not None:
            canonical = require_safe_gateway_origin(
                self.asr_file.origin,
                allow_plaintext_origin=self.allow_plaintext_origin,
                label=f"{GATEWAY_LANE_CATALOG_KEY} asr_file.origin",
            )
            object.__setattr__(self, "asr_file", AsrFileLane(origin=canonical))
        if self.tts_file is not None:
            if not isinstance(self.tts_file.shared_realtime_slot, bool):
                raise ValueError(
                    f"{GATEWAY_LANE_CATALOG_KEY} tts_file.shared_realtime_slot must be boolean"
                )
            canonical = require_safe_gateway_origin(
                self.tts_file.origin,
                allow_plaintext_origin=self.allow_plaintext_origin,
                label=f"{GATEWAY_LANE_CATALOG_KEY} tts_file.origin",
            )
            object.__setattr__(
                self,
                "tts_file",
                TtsFileLane(
                    origin=canonical,
                    shared_realtime_slot=self.tts_file.shared_realtime_slot,
                ),
            )
        if self.realtime_stream is not None:
            if self.realtime_stream.origin is not None:
                canonical = require_safe_gateway_origin(
                    self.realtime_stream.origin,
                    allow_plaintext_origin=self.allow_plaintext_origin,
                    label=f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream.origin",
                )
                object.__setattr__(
                    self,
                    "realtime_stream",
                    RealtimeStreamLane(origin=canonical),
                )
            else:
                if len(self.realtime_stream.routes) > _MAX_REALTIME_ROUTES:
                    raise ValueError(
                        f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream.routes exceeds "
                        f"{_MAX_REALTIME_ROUTES} entries"
                    )
                normalized_routes: list[RealtimeStreamRouteSpec] = []
                placements: set[tuple[str, str]] = set()
                destinations: set[tuple[str, int]] = set()
                for idx, route in enumerate(self.realtime_stream.routes):
                    identifier(route.gateway_id)
                    identifier(route.host_node_id)
                    canonical = require_safe_gateway_origin(
                        route.origin,
                        allow_plaintext_origin=self.allow_plaintext_origin,
                        label=(f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream.routes[{idx}].origin"),
                    )
                    parsed = urlsplit(canonical)
                    assert parsed.hostname is not None
                    default_port = 443 if parsed.scheme == "https" else 80
                    dest = (parsed.hostname, parsed.port or default_port)
                    if route.placement in placements or dest in destinations:
                        raise ValueError(
                            f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream.routes requires "
                            "distinct (gateway_id, host_node_id) placements and origins"
                        )
                    placements.add(route.placement)
                    destinations.add(dest)
                    normalized_routes.append(
                        RealtimeStreamRouteSpec(
                            gateway_id=route.gateway_id,
                            host_node_id=route.host_node_id,
                            origin=canonical,
                            credential=route.credential,
                        )
                    )
                object.__setattr__(
                    self,
                    "realtime_stream",
                    RealtimeStreamLane(routes=tuple(normalized_routes)),
                )

    @property
    def requires_shared_component_credential(self) -> bool:
        """Return whether at least one configured lane relies on the shared credential."""
        if self.asr_file is not None or self.tts_file is not None:
            return True
        if self.realtime_stream is not None:
            if self.realtime_stream.origin is not None:
                return True
            return any(route.credential is None for route in self.realtime_stream.routes)
        return False

    @classmethod
    def from_mapping(
        cls,
        payload: Mapping[str, Any],
        *,
        allow_plaintext_origin: str | None = None,
    ) -> GatewayLaneCatalog:
        if not isinstance(payload, Mapping):
            raise ValueError(f"{GATEWAY_LANE_CATALOG_KEY} must be a JSON object")
        unknown = set(payload) - _ALLOWED_LANES
        if unknown:
            raise ValueError(
                f"{GATEWAY_LANE_CATALOG_KEY} contains unknown lane(s): "
                f"{', '.join(sorted(str(k) for k in unknown))}"
            )

        asr_lane: AsrFileLane | None = None
        if (raw_asr := payload.get("asr_file")) is not None:
            if (
                not isinstance(raw_asr, Mapping)
                or set(raw_asr) != {"origin"}
                or not isinstance(raw_asr["origin"], str)
            ):
                raise ValueError(
                    f"{GATEWAY_LANE_CATALOG_KEY} asr_file requires exact field {{'origin'}}"
                )
            asr_lane = AsrFileLane(origin=raw_asr["origin"])

        tts_lane: TtsFileLane | None = None
        if (raw_tts := payload.get("tts_file")) is not None:
            if not isinstance(raw_tts, Mapping) or not (
                {"origin"} <= set(raw_tts) <= {"origin", "shared_realtime_slot"}
            ):
                raise ValueError(
                    f"{GATEWAY_LANE_CATALOG_KEY} tts_file requires 'origin' and optional "
                    "'shared_realtime_slot'"
                )
            if not isinstance(raw_tts["origin"], str):
                raise ValueError(f"{GATEWAY_LANE_CATALOG_KEY} tts_file.origin must be a string")
            shared = raw_tts.get("shared_realtime_slot", False)
            if not isinstance(shared, bool):
                raise ValueError(
                    f"{GATEWAY_LANE_CATALOG_KEY} tts_file.shared_realtime_slot must be boolean"
                )
            tts_lane = TtsFileLane(origin=raw_tts["origin"], shared_realtime_slot=shared)

        rt_lane: RealtimeStreamLane | None = None
        if (raw_rt := payload.get("realtime_stream")) is not None:
            if not isinstance(raw_rt, Mapping):
                raise ValueError(
                    f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream must be a JSON object"
                )
            if set(raw_rt) == {"origin"}:
                if not isinstance(raw_rt["origin"], str):
                    raise ValueError(
                        f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream.origin must be a string"
                    )
                rt_lane = RealtimeStreamLane(origin=raw_rt["origin"])
            elif set(raw_rt) == {"routes"}:
                raw_routes = raw_rt["routes"]
                if not isinstance(raw_routes, list) or not raw_routes:
                    raise ValueError(
                        f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream.routes must be "
                        "a non-empty list"
                    )
                parsed_routes: list[RealtimeStreamRouteSpec] = []
                for idx, entry in enumerate(raw_routes):
                    if not isinstance(entry, Mapping) or not (
                        {"gateway_id", "host_node_id", "origin"}
                        <= set(entry)
                        <= {"gateway_id", "host_node_id", "origin", "credential"}
                    ):
                        raise ValueError(
                            f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream.routes[{idx}] "
                            "has invalid fields"
                        )
                    gw_id = entry["gateway_id"]
                    node_id = entry["host_node_id"]
                    origin = entry["origin"]
                    raw_cred = entry.get("credential")
                    if (
                        not isinstance(gw_id, str)
                        or not isinstance(node_id, str)
                        or not isinstance(origin, str)
                        or (raw_cred is not None and not isinstance(raw_cred, str))
                    ):
                        raise ValueError(
                            f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream.routes[{idx}] "
                            "fields must be strings"
                        )
                    cred = (
                        _validate_component_token(
                            raw_cred,
                            context=f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream.routes[{idx}]",
                        )
                        if raw_cred is not None
                        else None
                    )
                    parsed_routes.append(
                        RealtimeStreamRouteSpec(
                            gateway_id=gw_id,
                            host_node_id=node_id,
                            origin=origin,
                            credential=cred,
                        )
                    )
                rt_lane = RealtimeStreamLane(routes=tuple(parsed_routes))
            else:
                raise ValueError(
                    f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream must declare exact key "
                    "'origin' or 'routes'"
                )

        return cls(
            asr_file=asr_lane,
            tts_file=tts_lane,
            realtime_stream=rt_lane,
            allow_plaintext_origin=allow_plaintext_origin,
        )

    @classmethod
    def from_file(
        cls,
        path: Path,
        *,
        allow_plaintext_origin: str | None = None,
    ) -> GatewayLaneCatalog:
        try:
            info = path.lstat()
        except OSError as error:
            raise ValueError(f"{GATEWAY_LANE_CATALOG_KEY} cannot read {path}: {error}") from None
        if not stat.S_ISREG(info.st_mode) or (info.st_mode & 0o077) != 0:
            raise ValueError(
                f"{GATEWAY_LANE_CATALOG_KEY} must be a regular private file with mode "
                "0600 or stricter"
            )
        try:
            raw_bytes = path.read_bytes()
        except OSError as error:
            raise ValueError(f"{GATEWAY_LANE_CATALOG_KEY} cannot read {path}: {error}") from None
        if not 0 < len(raw_bytes) <= _MAX_CATALOG_BYTES:
            raise ValueError(
                f"{GATEWAY_LANE_CATALOG_KEY} must be non-empty and <= {_MAX_CATALOG_BYTES} bytes"
            )
        try:
            decoded = raw_bytes.decode("utf-8")
            payload = json.loads(
                decoded,
                object_pairs_hook=_unique_object_pairs,
                parse_constant=_reject_nonfinite,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
            raise ValueError(f"{GATEWAY_LANE_CATALOG_KEY} invalid JSON: {error}") from None
        return cls.from_mapping(payload, allow_plaintext_origin=allow_plaintext_origin)


__all__ = [
    "GATEWAY_LANE_CATALOG_KEY",
    "AsrFileLane",
    "GatewayLaneCatalog",
    "RealtimeStreamLane",
    "RealtimeStreamRouteSpec",
    "TtsFileLane",
]
