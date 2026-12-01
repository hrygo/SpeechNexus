#!/usr/bin/env python3
"""The per-instance Service must select the generation the ledger says is current.

`engine-asr-1` exists so that nobody has to name a Pod, but "the Service is stable" is
not the same fact as "the Service points at the current generation". Today a selector
that still matches an old Pod (or no Pod at all) fails silently: executions land on a
retired generation, or the path simply has no endpoint while every manifest looks right.
This reads the three facts that decide it and refuses when they disagree:

1. the endpoint document's ``target.instance_generation`` -- written by
   ``render-endpoint.py`` from ``runtime_instance_heads.current_generation``, i.e. the
   ledger's answer, not an operator's;
2. the generation of the Pod the Service actually selects -- from the EndpointSlice
   targets, whose names are ``<prefix>-<generation>``;
3. the address the gateway dials -- it must *be* the Service's ClusterIP. There is no
   tolerated intermediate hop any more: the port shim was deleted, so an address that is
   not the ClusterIP is a real disagreement, not a topology choice (``--mode shim`` is
   refused with an explanation).

``kubectl`` is an argument rather than an assumption, so the same check runs against a
recorded ``--cluster-facts`` file (JSON from
``kubectl get svc,endpointslice -o json``) when no cluster is reachable. Exit codes:
0 all facts agree, 1 they disagree (the message names which and both values), 2 the
check could not run.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

GENERATION_IN_NAME = re.compile(r"-(\d+)$")


class EngineServiceError(RuntimeError):
    """The facts disagree; the message names which fact and both values."""


def _kubectl_json(kubectl: str, *arguments: str) -> dict[str, Any]:
    completed = subprocess.run(
        [*kubectl.split(), *arguments], capture_output=True, text=True, check=False
    )
    if completed.returncode != 0:
        raise EngineServiceError(
            f"kubectl {' '.join(arguments)} failed ({completed.returncode}): "
            f"{completed.stderr.strip()[:400]}"
        )
    try:
        document = json.loads(completed.stdout)
    except ValueError as error:
        raise EngineServiceError(
            f"kubectl {' '.join(arguments)} returned no JSON: {error}"
        ) from None
    if not isinstance(document, dict):
        raise EngineServiceError(f"kubectl {' '.join(arguments)} returned a non-object")
    return document


def service_facts(document: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """The ClusterIP and selector of the one reviewed Service.

    ``kubectl get svc <name> -o json`` answers with the object itself while
    ``get svc -o json`` answers with a list, so both shapes are accepted rather than
    imposing one spelling on the runbook.
    """
    if "spec" in document:
        service: Any = document
    else:
        items = document.get("items")
        if not isinstance(items, list) or len(items) != 1:
            raise EngineServiceError(f"expected exactly one Service, read {items}")
        service = items[0]
    spec = service.get("spec") if isinstance(service, dict) else None
    if not isinstance(spec, dict):
        raise EngineServiceError("the Service document has no spec")
    address = spec.get("clusterIP")
    selector = spec.get("selector")
    if not isinstance(address, str) or not isinstance(selector, dict):
        raise EngineServiceError("the Service has no ClusterIP or no selector")
    return address, {str(key): str(value) for key, value in selector.items()}


def selected_pods(document: dict[str, Any]) -> list[str]:
    """The Pod names the Service currently routes to, across every EndpointSlice."""
    names: list[str] = []
    items = document.get("items")
    if not isinstance(items, list):
        raise EngineServiceError("the EndpointSlice document has no items")
    for slice_document in items:
        if not isinstance(slice_document, dict):
            continue
        for endpoint in slice_document.get("endpoints") or []:
            if not isinstance(endpoint, dict):
                continue
            if endpoint.get("conditions", {}).get("ready") is False:
                continue
            target = endpoint.get("targetRef") or {}
            name = target.get("name")
            if isinstance(name, str):
                names.append(name)
    return sorted(set(names))


def generations_of(names: list[str]) -> set[int]:
    found: set[int] = set()
    for name in names:
        match = GENERATION_IN_NAME.search(name)
        if match is not None:
            found.add(int(match.group(1)))
    return found


def endpoint_facts(path: Path) -> tuple[str, int, int]:
    """The rendered address pair and the ledger's generation, from one document."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise EngineServiceError(f"cannot read the endpoint document: {error}") from None
    if not isinstance(document, dict):
        raise EngineServiceError("the endpoint document is not a JSON object")
    target = document.get("target")
    address = document.get("address")
    port = document.get("port")
    generation = target.get("instance_generation") if isinstance(target, dict) else None
    if not isinstance(address, str) or not isinstance(port, int) or not isinstance(generation, int):
        raise EngineServiceError("the endpoint document is missing address/port/generation")
    return address, port, generation


def verdict(
    *, ledger_generation: int, paired_generation: int, address: str, cluster_ip: str
) -> str:
    """One sentence per fact, raising on the first disagreement."""
    if paired_generation != ledger_generation:
        raise EngineServiceError(
            f"the Service selects generation {paired_generation} while the ledger's current "
            f"generation is {ledger_generation}"
        )
    if address != cluster_ip:
        raise EngineServiceError(
            f"the gateway is configured for {address} while the Service's ClusterIP is "
            f"{cluster_ip}; re-render and restart the gateway"
        )
    return (
        f"generation {ledger_generation} selected by the Service; "
        f"gateway hop {address}; Service ClusterIP {cluster_ip}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint-file", type=Path, required=True)
    parser.add_argument("--service", default="engine-asr-1")
    parser.add_argument("--namespace", default="speechnexus")
    parser.add_argument(
        "--mode",
        choices=("direct", "shim"),
        default="direct",
        help="direct is the only supported value; shim is refused (the port shim is gone)",
    )
    parser.add_argument("--kubectl", default="kubectl")
    parser.add_argument(
        "--cluster-facts",
        type=Path,
        help="recorded JSON instead of a live cluster: {'service': ..., 'endpointslices': ...}",
    )
    arguments = parser.parse_args(argv)
    if arguments.mode == "shim":
        print(
            "check-engine-service: --mode shim was removed with the port shim; the gateway "
            "dials the Service's ClusterIP directly, so there is no intermediate hop to "
            "tolerate. Nothing was checked -- use --mode direct.",
            file=sys.stderr,
        )
        return 2

    try:
        address, port, ledger_generation = endpoint_facts(arguments.endpoint_file)
        if arguments.cluster_facts is not None:
            recorded = json.loads(arguments.cluster_facts.read_text(encoding="utf-8"))
            service_document = recorded["service"]
            slice_document = recorded["endpointslices"]
        else:
            service_document = _kubectl_json(
                arguments.kubectl,
                "-n",
                arguments.namespace,
                "get",
                "svc",
                arguments.service,
                "-o",
                "json",
            )
            slice_document = _kubectl_json(
                arguments.kubectl,
                "-n",
                arguments.namespace,
                "get",
                "endpointslice",
                "-l",
                f"kubernetes.io/service-name={arguments.service}",
                "-o",
                "json",
            )
        cluster_ip, selector = service_facts(service_document)
        names = selected_pods(slice_document)
        generations = generations_of(names)
        if not names:
            raise EngineServiceError(
                "the Service selects no Pods "
                f"(selector {selector}); endpoints are empty, so no generation can be served"
            )
        if len(generations) != 1:
            raise EngineServiceError(
                f"the Service selects {len(generations)} generations {sorted(generations)} "
                f"from Pods {names}"
            )
        sentence = verdict(
            ledger_generation=ledger_generation,
            paired_generation=next(iter(generations)),
            address=address,
            cluster_ip=cluster_ip,
        )
    except (EngineServiceError, KeyError, ValueError, OSError) as error:
        print(f"engine service generation: FAILED: {error}", file=sys.stderr)
        return 1
    print(f"engine service generation: ok — {sentence}")
    print(f"endpoint document: {address}:{port}, generation {ledger_generation}")
    print(f"selector: {selector}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
