#!/usr/bin/env python3
"""Step 3: turn the reachability fact into a regression check for the engine path.

The engine path claim used to depend on an operator noticing that a drill "did not
work". After `#1351` the gateway publishes the fact itself, so the drill is a
mechanical three-point check:

1. with the hop up, ``GET /engine-reachability`` reports ``observed/reachable``;
2. with the hop down, a fresh probe reports ``reachable == false`` and ``/readyz``
   stays 200, because readiness answers the *control
   plane* and an engine restart must not make abort/recovery look dead;
3. after the hop returns, a fresh probe reports ``reachable == true``.

The command that takes the hop down is supplied by the caller (``--stop`` /
``--start``), so this works for the port shim, a direct Service hop, or a temporary
blackhole. Once ``--stop`` is attempted, the drill runs ``--start`` even if the
stop command or the down checks fail. Supply a recovery command that is safe to
repeat and safe when the hop is already up. Nothing here decides whether a *job*
failed: the fact is an observation.

Exit codes: 0 all three points held; 1 a point or recovery failed; 2 bad arguments.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any


class CheckFailedError(RuntimeError):
    """A point of the drill did not hold; the message carries the observed facts."""


def _get(url: str, timeout: float) -> tuple[int, dict[str, Any] | str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as answer:
            body = answer.read().decode("utf-8", "replace")
            try:
                return answer.status, json.loads(body)
            except ValueError:
                return answer.status, body
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")
        try:
            return error.code, json.loads(body)
        except ValueError:
            return error.code, body
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return 0, f"{type(error).__name__}: {error}"


def fact(url: str, timeout: float) -> dict[str, Any]:
    status, document = _get(url.rstrip("/") + "/engine-reachability", timeout)
    if status != 200 or not isinstance(document, dict):
        raise CheckFailedError(f"GET /engine-reachability answered {status}: {document}")
    return document


def wait_for(
    url: str, *, reachable: bool, timeout: float, interval: float, label: str
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | str = "never read"
    first_observed_at: int | None = None
    while time.monotonic() < deadline:
        try:
            current = fact(url, timeout=min(interval * 4, 10))
        except CheckFailedError as error:
            last = str(error)
        else:
            last = current
            observed_at = current.get("observed_at_us")
            if type(observed_at) is int:
                # The first read after the command can still be the pre-command cache.
                if first_observed_at is None:
                    first_observed_at = observed_at
                elif observed_at > first_observed_at and current.get("reachable") is reachable:
                    return current
        time.sleep(interval)
    raise CheckFailedError(f"{label}: no fresh observation with reachable={reachable}; last={last}")


def run(command: str) -> None:
    completed = subprocess.run(command, shell=True, capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        raise CheckFailedError(
            f"command failed ({completed.returncode}): {command}\n{completed.stderr.strip()}"
        )


def check_hop_down(gateway: str, stop: str, *, timeout: float, interval: float) -> None:
    started = time.monotonic()
    run(stop)
    red = wait_for(gateway, reachable=False, timeout=timeout, interval=interval, label="hop down")
    took = time.monotonic() - started
    print(
        f"2. hop down: reachable=False after {took:.1f}s "
        f"(consecutive_failures={red.get('consecutive_failures')})"
    )

    ready_status, ready_body = _get(gateway.rstrip("/") + "/readyz", 5)
    print(
        f"   /readyz={ready_status} "
        "(readiness is the control plane; the engine hop is a capability red)"
    )
    if ready_status != 200:
        raise CheckFailedError(
            f"/readyz answered {ready_status} while only the engine hop was down: {ready_body}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", default="http://127.0.0.1:8010")
    parser.add_argument("--stop", required=True, help="command that takes the engine hop down")
    parser.add_argument(
        "--start", required=True, help="repeatable command that restores the engine hop"
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--interval", type=float, default=1.0)
    arguments = parser.parse_args(argv)
    gateway = arguments.gateway
    try:
        before = fact(gateway, timeout=5)
        print(
            f"1. hop up: reachable={before.get('reachable')} "
            f"at {before.get('address')}:{before.get('port')}"
        )
        if before.get("reachable") is not True:
            raise CheckFailedError(f"the fact is not reachable before the drill: {before}")

        drill_failed = False
        try:
            check_hop_down(
                gateway, arguments.stop, timeout=arguments.timeout, interval=arguments.interval
            )
        except CheckFailedError as error:
            drill_failed = True
            print(f"engine-path regression: FAILED: {error}", file=sys.stderr)
        finally:
            started = time.monotonic()
            try:
                run(arguments.start)
                green = wait_for(
                    gateway,
                    reachable=True,
                    timeout=arguments.timeout,
                    interval=arguments.interval,
                    label="hop back",
                )
            except CheckFailedError as error:
                raise CheckFailedError(
                    f"hop recovery failed: {error}; rerun the command supplied as --start "
                    "and verify reachable=true on /engine-reachability"
                ) from error
            elapsed = time.monotonic() - started
            print(
                f"3. hop back: reachable=True after {elapsed:.1f}s "
                f"(address={green.get('address')}:{green.get('port')})"
            )
    except CheckFailedError as error:
        print(f"engine-path regression: FAILED: {error}", file=sys.stderr)
        return 1
    if drill_failed:
        return 1
    print("engine-path regression: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
