#!/usr/bin/env python3
"""Write the gateway endpoint's address pair from the deployment's rendered values.

``gateway-file-asr-endpoint.json`` carries two different kinds of fact:

* ``target.instance_generation`` is a ledger fact -- ``deploy/cluster/render-endpoint.py``
  owns it; and
* ``address`` / ``port`` are **deployment** facts -- they must come from the same
  rendered value the rest of the chain reads, never from an operator's memory.

The default chain is ``gateway -> ENGINE_ADDRESS`` (the engine Service's ClusterIP, the
only form the host can resolve); ``--mode shim`` keeps the labelled form
``gateway -> host loopback (the port shim) -> ENGINE_ADDRESS`` available while the shim
is still in front. Both are derived here from one place, and ``--check`` answers whether
the file still agrees:

    python3 deploy/cluster/render-gateway-endpoint.py \
        --file .runtime/cluster/compute/gateway-file-asr-endpoint.json

    python3 deploy/cluster/render-gateway-endpoint.py --check --file ...

``--mode shim`` reads the shim's rendered listen pair (``SPEECHNEXUS_ENGINE_SHIM_LISTEN_*``
in ``compute.env``, defaulting to the compose file's values); ``--mode direct`` reads
``ENGINE_ADDRESS`` from the same file. Only ``address`` and ``port`` are rewritten: the
generation, binding revision, served model and bearer token are carried through
untouched, so this can never silently re-point the target identity.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

DEFAULT_SHIMMED = ("127.0.0.1", 18190)
MODES = ("shim", "direct")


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
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def declared_pair(mode: str, values: Mapping[str, str]) -> tuple[str, int]:
    """The address pair this deployment declares for the gateway's engine hop."""
    if mode == "direct":
        address = values.get("ENGINE_ADDRESS")
        if not address:
            raise RenderError("direct mode needs ENGINE_ADDRESS in the rendered values")
        return parse_host_port(address, what="ENGINE_ADDRESS")
    host = values.get("SPEECHNEXUS_ENGINE_SHIM_LISTEN_HOST", DEFAULT_SHIMMED[0])
    port_text = values.get("SPEECHNEXUS_ENGINE_SHIM_LISTEN_PORT", str(DEFAULT_SHIMMED[1]))
    if not port_text.isdigit():
        raise RenderError(f"shim listen port is not a number: {port_text!r}")
    return host, int(port_text)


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
    parser.add_argument("--mode", choices=MODES, default="direct")
    parser.add_argument("--check", action="store_true", help="report drift without writing")
    arguments = parser.parse_args(argv)

    try:
        pair = declared_pair(arguments.mode, read_values(arguments.values))
        document = json.loads(arguments.file.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise RenderError("the endpoint document is not a JSON object")
        address, port = pair
    except (OSError, ValueError, RenderError) as error:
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
    arguments.file.write_text(
        json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    arguments.file.chmod(0o600)
    print(f"render-gateway-endpoint: wrote {address}:{port} (mode={arguments.mode})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
