#!/usr/bin/env python3
"""What does one network hop to the engine cost, measured against the same engine?

The plan's rule for this measurement: compare only the *same* engine generation and the
same command path, and explain any difference above 10 ms. Two hops can be compared at
once -- whatever hop the caller names, e.g. the Service's ClusterIP -- because all of them end
at the same generation; the only difference is the user-space forward in between.

* ``--samples`` sequential probes per target, each on a fresh connection (the costliest
  honest case: a keep-alive connection would hide connect time);
* median, p95 and min per target, then the median delta with an explicit verdict against
  the 10 ms threshold;
* the gateway's own view (``GET /engine-reachability``) printed beside the numbers, so a
  measurement taken while the gateway is pointed somewhere else is visible immediately
  rather than discovered later.

Reading the numbers: this is the hop, not the whole execution. A file-ASR execution adds
staging, decode and the engine's own compute on top, and those are identical on both
paths, so the delta is exactly what that hop contributes.

Exit codes: 0 measured (even if slow -- the verdict is printed), 2 a target could not be
probed at all.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.request

THRESHOLD_MS = 10.0


def probe(url: str, timeout: float) -> float:
    """One health request on a fresh connection, in milliseconds."""
    started = time.perf_counter()
    with urllib.request.urlopen(url, timeout=timeout) as answer:
        answer.read()
        if answer.status != 200:
            raise urllib.error.HTTPError(url, answer.status, "not 200", answer.headers, None)
    return (time.perf_counter() - started) * 1000.0


def sample(url: str, *, samples: int, timeout: float) -> dict[str, float]:
    timings: list[float] = []
    for _ in range(samples):
        timings.append(probe(url, timeout))
        time.sleep(0.05)
    ordered = sorted(timings)
    index = max(0, min(len(ordered) - 1, round(0.95 * (len(ordered) - 1))))
    return {
        "median_ms": statistics.median(ordered),
        "p95_ms": ordered[index],
        "min_ms": ordered[0],
        "max_ms": ordered[-1],
        "samples": len(ordered),
    }


def gateway_view(gateway: str, timeout: float) -> dict[str, object]:
    url = gateway.rstrip("/") + "/engine-reachability"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as answer:
            document = json.loads(answer.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
        return {"error": f"{type(error).__name__}: {error}"}
    if not isinstance(document, dict):
        return {"error": "not a JSON object"}
    return {
        key: document.get(key)
        for key in ("status", "reachable", "address", "port", "instance_generation", "last_error")
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--target",
        action="append",
        required=True,
        metavar="NAME=URL",
        help="one hop to measure, e.g. service=http://engine-asr-1:18190 (repeatable)",
    )
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--gateway", default="http://127.0.0.1:8010")
    arguments = parser.parse_args(argv)

    targets: list[tuple[str, str]] = []
    for entry in arguments.target:
        name, separator, url = entry.partition("=")
        if not separator or not name or not url:
            print(f"measure-engine-hop: --target wants NAME=URL, got {entry!r}", file=sys.stderr)
            return 2
        targets.append((name, url.rstrip("/") + "/health"))

    view = gateway_view(arguments.gateway, arguments.timeout)
    print(f"gateway view: {json.dumps(view, ensure_ascii=False)}")
    results: dict[str, dict[str, float]] = {}
    for name, url in targets:
        try:
            result = sample(url, samples=arguments.samples, timeout=arguments.timeout)
        except (urllib.error.URLError, TimeoutError, OSError, urllib.error.HTTPError) as error:
            print(f"measure-engine-hop: {name} could not be probed: {error}", file=sys.stderr)
            return 2
        results[name] = result
        print(
            f"{name}: n={result['samples']} median={result['median_ms']:.2f} ms "
            f"p95={result['p95_ms']:.2f} ms "
            f"min={result['min_ms']:.2f} ms max={result['max_ms']:.2f} ms"
        )

    if len(results) >= 2:
        names = list(results)
        base = names[0]
        for other in names[1:]:
            delta = results[other]["median_ms"] - results[base]["median_ms"]
            verdict = (
                "within the sub-millisecond expectation"
                if abs(delta) <= THRESHOLD_MS
                else f"above the {THRESHOLD_MS:.0f} ms threshold — explain before accepting"
            )
            print(f"median delta {other} - {base}: {delta:+.2f} ms ({verdict})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
