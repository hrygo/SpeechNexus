#!/usr/bin/env python3
"""Publish a controller-created engine on the host loopback.

The node controller creates engine containers without publishing ports, so an engine
it prepares is reachable only on its Docker network (``172.17.0.x:18190``). The
binding endpoint and the bridge tunnel both address ``127.0.0.1:18190``, so the
gateway and the in-cluster readiness check cannot reach it.

This process is the missing hop: it listens on the loopback and forwards every
connection to the engine's container address. It is a development adapter for a
real gap (the approved-template schema has no port field), not a production
component; the plan records it as a named deviation.

The container address changes with every prepare, so ``ENGINE_ADDRESS`` is read at
connect time from the environment of this process; restart the service after a new
instance is prepared with a different address.
"""

from __future__ import annotations

import contextlib
import os
import socket
import sys
import threading

LISTEN_HOST = os.environ.get("SPEECHNEXUS_ENGINE_SHIM_LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("SPEECHNEXUS_ENGINE_SHIM_LISTEN_PORT", "18190"))
TARGET = os.environ.get("SPEECHNEXUS_ENGINE_SHIM_TARGET", "")
BUFFER = 65536


def pump(source: socket.socket, sink: socket.socket) -> None:
    try:
        while True:
            chunk = source.recv(BUFFER)
            if not chunk:
                break
            sink.sendall(chunk)
    except OSError:
        pass
    finally:
        for side in (source, sink):
            with contextlib.suppress(OSError):
                side.shutdown(socket.SHUT_RDWR)


def handle(client: socket.socket, target: tuple[str, int]) -> None:
    try:
        upstream = socket.create_connection(target, timeout=10)
    except OSError as error:
        print(f"engine shim: cannot reach {target[0]}:{target[1]}: {error}", file=sys.stderr)
        client.close()
        return
    client.settimeout(None)
    upstream.settimeout(None)
    threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
    threading.Thread(target=pump, args=(upstream, client), daemon=True).start()


def parse_target(value: str, *, listen: tuple[str, int]) -> tuple[str, int]:
    """The one forwarded target, or a refusal that names the value.

    The shim has exactly one job: forward the loopback port to the target the
    deployment rendered. It resolves no names, rewrites no paths and retries nothing,
    so a target that cannot be used as-is must stop startup instead of degrading into
    a silent half-hop. Self-forwarding (the target *is* the listen socket) would
    recurse forever, so it is refused here rather than discovered as a hang.
    """
    host, separator, port_text = value.rpartition(":")
    if not separator or not host or not port_text.isdigit():
        raise SystemExit(f"SPEECHNEXUS_ENGINE_SHIM_TARGET must be host:port, got {value!r}")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise SystemExit(f"SPEECHNEXUS_ENGINE_SHIM_TARGET port is out of range: {value!r}")
    if (host, port) == listen:
        raise SystemExit(
            f"SPEECHNEXUS_ENGINE_SHIM_TARGET forwards to itself ({value!r}); "
            "set the rendered engine address instead of the listen socket"
        )
    if port == listen[1] and host in ("0.0.0.0", "::"):
        raise SystemExit(f"SPEECHNEXUS_ENGINE_SHIM_TARGET is ambiguous: {value!r}")
    return host, port


def main() -> int:
    if not TARGET:
        raise SystemExit("SPEECHNEXUS_ENGINE_SHIM_TARGET must be host:port")
    target = parse_target(TARGET, listen=(LISTEN_HOST, LISTEN_PORT))
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((LISTEN_HOST, LISTEN_PORT))
    server.listen(64)
    # One line an operator can diff against `GET /engine-reachability`.
    print(
        f"engine shim: {LISTEN_HOST}:{LISTEN_PORT} -> {target[0]}:{target[1]} "
        "(single hop, no rewrite, no retry)",
        flush=True,
    )
    while True:
        client, _ = server.accept()
        threading.Thread(target=handle, args=(client, target), daemon=True).start()


if __name__ == "__main__":
    raise SystemExit(main())
