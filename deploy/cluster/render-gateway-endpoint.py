#!/usr/bin/env python3
"""Write a controlled file or realtime engine endpoint from rendered values.

``gateway-file-asr-endpoint.json`` carries two different kinds of fact:

* ``target.instance_generation`` is a ledger fact -- ``deploy/cluster/render-endpoint.py``
  owns it; and
* ``address`` / ``port`` are **deployment** facts -- they must come from the same
  rendered value the rest of the chain reads, never from an operator's memory.

The chain is ``gateway -> ENGINE_ADDRESS`` (the engine Service's ClusterIP, the only
form the host can resolve). It is derived here from one place, and ``--check`` answers
whether the file still agrees:

    python3 deploy/cluster/render-gateway-endpoint.py \
        --file .runtime/cluster/compute/gateway-file-asr-endpoint.json

    python3 deploy/cluster/render-gateway-endpoint.py --check --file ...

``--mode direct`` (the only supported mode) reads ``ENGINE_ADDRESS`` from the rendered
values. Only ``address`` and ``port`` are rewritten: the generation, binding revision,
served model and bearer token are carried through untouched, so this can never silently
re-point the target identity.

``--kind tts`` reads ``FILE_TTS_ENGINE_ADDRESS`` for the enabled CustomVoice lane.
``--service-manifest`` emits a ClusterIP Service scoped to the descriptor's instance,
generation, node and listener port. The output contains only Service fields.
``--kind asr-realtime``, ``--kind asr-preview-realtime`` and ``--kind tts-realtime``
use independently rendered addresses and support generation-specific ClusterIP
Services. The realtime Service port must agree with the approved engine listener.

``--mode shim`` is gone, and asking for it is an error rather than a silent fallback: the
port shim was deleted once the gateway dialled the Service directly, so rendering a
loopback pair would produce an endpoint nothing listens on. The refusal names the
replacement instead of leaving an operator to guess why the file was not written.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

CLUSTER = Path(__file__).resolve().parent
sys.path[:0] = [str(CLUSTER), str(CLUSTER / "compute")]
from file_tts import ADDRESS, FLAG, enabled, parse_env, service_pair, write_private  # noqa: E402
from stage_realtime import ASR_PREVIEW_LANE, LANES  # noqa: E402

MODES = ("direct",)
#: Kept only so asking for it fails with an explanation instead of an argparse usage dump.
REMOVED_MODES = ("shim",)
# The controller lowercases and rewrites other characters when creating Pod
# labels. Restrict bootstrap selectors to identities that survive intact.
_POD_LABEL_VALUE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_REALTIME_ENDPOINTS = {
    "asr-realtime": ("asr", "asr-realtime"),
    "asr-preview-realtime": (ASR_PREVIEW_LANE, "asr-realtime"),
    "tts-realtime": ("tts", "tts-realtime"),
}
_SERVICE_KINDS = ("asr", "tts", *_REALTIME_ENDPOINTS)


class RenderError(RuntimeError):
    """The declared values cannot produce a usable address pair."""


def parse_host_port(value: str, *, what: str) -> tuple[str, int]:
    host, separator, port_text = value.rpartition(":")
    if not separator or not host or not port_text.isdigit():
        raise RenderError(f"{what} must be host:port, got {value!r}")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise RenderError(f"{what} port is out of range: {value!r}")
    return host.strip("[]"), port


def read_values(path: Path) -> dict[str, str]:
    return parse_env(path.read_text(encoding="utf-8"))


def declared_pair(values: Mapping[str, str], kind: str = "asr") -> tuple[str, int]:
    """The address pair this deployment declares for the gateway's engine hop."""
    if kind == "tts":
        if not enabled(values):
            raise RenderError(f"TTS endpoint rendering requires {FLAG}=true")
        return service_pair(values, ADDRESS)
    if kind in _REALTIME_ENDPOINTS:
        lane, _ = _REALTIME_ENDPOINTS[kind]
        address_key, _, _ = LANES[lane]
        return service_pair(values, address_key)
    address = values.get("ENGINE_ADDRESS")
    if not address:
        raise RenderError("direct mode needs ENGINE_ADDRESS in the rendered values")
    return parse_host_port(address, what="ENGINE_ADDRESS")


def validate_target(document: Mapping[str, Any], kind: str) -> Mapping[str, Any]:
    target = document.get("target")
    if kind in _REALTIME_ENDPOINTS:
        _, expected_pool = _REALTIME_ENDPOINTS[kind]
    else:
        expected_pool = kind + "-batch"
    if (
        document.get("protocol") != "vllm_api_key_v1"
        or not isinstance(target, Mapping)
        or target.get("pool_id") != expected_pool
    ):
        raise RenderError(f"{kind} rendering requires a controlled {expected_pool} target")
    return target


def service_manifest(
    document: Mapping[str, Any], target: Mapping[str, Any], kind: str, *, name: str | None = None
) -> dict[str, Any]:
    name = f"engine-{kind}" if name is None else name
    if re.fullmatch(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", name) is None:
        raise RenderError("--service-name must be a DNS label beginning with a lowercase letter")
    node, instance, generation, port = (
        target.get("host_node_id"),
        target.get("instance_id"),
        target.get("instance_generation"),
        document.get("port"),
    )
    if (
        not isinstance(node, str)
        or _POD_LABEL_VALUE.fullmatch(node) is None
        or not isinstance(instance, str)
        or _POD_LABEL_VALUE.fullmatch(instance) is None
    ):
        raise RenderError("engine Service requires a label-compatible node and instance")
    if type(generation) is not int or not 1 <= generation <= 2**63 - 1:
        raise RenderError("engine Service requires a valid instance generation")
    if type(port) is not int or not 1 <= port <= 65535:
        raise RenderError("engine Service requires a valid port")
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": name, "namespace": "speechnexus"},
        "spec": {
            "type": "ClusterIP",
            "selector": {
                "speechnexus.io/managed-by": "speechnexus-node-controller",
                "speechnexus.io/instance-id": instance,
                "speechnexus.io/node-id": node,
                "speechnexus.io/pool-id": target["pool_id"],
                "speechnexus.io/generation": str(generation),
            },
            "ports": [{"name": "http", "port": port, "targetPort": port}],
        },
    }


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise RenderError("the endpoint document contains duplicate keys")
    return value


def read_endpoint(path: Path, kind: str) -> dict[str, Any]:
    if kind not in _REALTIME_ENDPOINTS:
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise RenderError("the endpoint document is not a JSON object")
        return document

    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        metadata = os.fstat(handle.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise RenderError("the endpoint document must be a regular file")
        payload = handle.read(16_385)
    if not 0 < len(payload) <= 16_384:
        raise RenderError("the endpoint document must fit within 16 KiB")
    result = json.loads(payload, object_pairs_hook=unique_object)
    if not isinstance(result, dict):
        raise RenderError("the endpoint document is not a JSON object")
    if "bearer_token" in result and metadata.st_mode & 0o077:
        raise RenderError("the credential-bearing realtime endpoint must be a private file")
    return result


def rewritten(document: Mapping[str, Any], address: str, port: int) -> dict[str, Any]:
    """The same endpoint document pointing at the declared hop."""
    if not isinstance(document.get("target"), Mapping):
        raise RenderError("the endpoint document has no target object")
    updated = dict(document)
    updated["address"] = address
    updated["port"] = port
    return updated


def disagreements(document: Mapping[str, Any], address: str, port: int) -> list[str]:
    found: list[str] = []
    if document.get("address") != address:
        found.append(f"address is {document.get('address')!r}, declared {address!r}")
    if document.get("port") != port:
        found.append(f"port is {document.get('port')!r}, declared {port!r}")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, required=True, help="endpoint document to read")
    parser.add_argument(
        "--values",
        type=Path,
        default=Path(".runtime/cluster/compute.env"),
        help="rendered values file (default: .runtime/cluster/compute.env)",
    )
    parser.add_argument("--mode", choices=(*MODES, *REMOVED_MODES), default="direct")
    parser.add_argument("--kind", choices=_SERVICE_KINDS, default="asr")
    parser.add_argument("--check", action="store_true", help="report drift without writing")
    parser.add_argument(
        "--service-manifest",
        action="store_true",
        help="render a generation-specific Service as JSON",
    )
    parser.add_argument("--service-name", help="distinct Service name for another host or instance")
    arguments = parser.parse_args(argv)
    if arguments.mode in REMOVED_MODES:
        print(
            f"render-gateway-endpoint: --mode {arguments.mode} was removed with the port "
            "shim; the gateway dials ENGINE_ADDRESS (the engine Service's ClusterIP) "
            "directly. Nothing was written -- use --mode direct.",
            file=sys.stderr,
        )
        return 2

    try:
        if arguments.service_name is not None and not arguments.service_manifest:
            raise RenderError("--service-name requires --service-manifest")
        if arguments.service_manifest and arguments.check:
            raise RenderError("use either --service-manifest or --check")
        pair = (
            None
            if arguments.service_manifest
            else declared_pair(read_values(arguments.values), arguments.kind)
        )
        document = read_endpoint(arguments.file, arguments.kind)
        target = validate_target(document, arguments.kind)
        if pair is None:
            service = service_manifest(
                document, target, arguments.kind, name=arguments.service_name
            )
            print(json.dumps(service, indent=2))
            return 0
        address, port = pair
        if arguments.kind in _REALTIME_ENDPOINTS:
            service_manifest(document, target, arguments.kind)
            if document["port"] != port:
                raise RenderError(
                    "the realtime Service port disagrees with the approved listener port"
                )
    except (OSError, ValueError, RenderError, RecursionError) as error:
        print(f"render-gateway-endpoint: {error}", file=sys.stderr)
        return 2

    if arguments.check:
        found = disagreements(document, address, port)
        for line in found:
            print(f"render-gateway-endpoint: {line}", file=sys.stderr)
        if found:
            return 1
        print(f"render-gateway-endpoint: {document.get('address')}:{document.get('port')} matches")
        return 0

    updated = rewritten(document, address, port)
    write_private(arguments.file, json.dumps(updated, ensure_ascii=False, indent=2) + "\n")
    print(f"render-gateway-endpoint: wrote {address}:{port} (mode={arguments.mode})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
