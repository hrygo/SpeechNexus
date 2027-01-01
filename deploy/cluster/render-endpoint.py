#!/usr/bin/env python3
"""Write the gateway's private endpoint's instance generation from the ledger.

``gateway-file-asr-endpoint.json`` names which ``(instance_id, instance_generation)``
the execution gateway should submit to. The generation is a fact only the
coordination database holds: ``runtime_instance_heads.current_generation`` is the one
definition point, and it advances when the controller prepares a new generation. A
hand-typed number in the endpoint file therefore has two failure modes and no alarm
for either (#1291):

* it lags the ledger, so every submit is refused with ``stale_instance_generation``
  while the read side keeps reporting the instance as valid; or
* it leads the ledger, so the gateway submits to a generation the coordinator has
  not accepted.

Both are silent until the receipt runs out, which is the failure #1253/#1286 already
spent a round on. This script removes the literal from the operator's hands:

    # after a generation change, use the credential-free input
    SPEECHNEXUS_DATABASE_URL=... python3 deploy/cluster/render-endpoint.py \
        --file "$engine_target_input"

    # in any check: exit 1 when the file disagrees with the ledger
    ... --file ... --check

Under ``protocol == "vllm_api_key_v2"`` (WS-4 / S2.1), the descriptor is permanently
credential-free (``bearer_token`` is forbidden) and ``target.instance_generation`` may be
omitted because ``LedgerGenerationProjector`` projects ``current_generation`` dynamically
from ``sn_gateway_query`` at runtime. ``--check`` still verifies that the instance head
exists in the ledger and (for realtime pools) that all placement pins agree.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from shlex import quote
from typing import Any

DEFAULT_SCHEMA = "speech"

_GENERATION_QUERY = "SELECT current_generation FROM runtime_instance_heads WHERE instance_id = %s"
_REALTIME_HEAD_QUERY = (
    "SELECT h.current_generation, e.host_node_id, e.gateway_id, e.pool_id, e.binding_revision_id "
    "FROM runtime_instance_heads AS h JOIN engine_instances AS e "
    "ON e.instance_id = h.instance_id AND e.instance_generation = h.current_generation "
    "WHERE h.instance_id = %s"
)
_REALTIME_POOLS = ("asr-realtime", "tts-realtime")
_ROUTING_FIELDS = ("host_node_id", "gateway_id", "pool_id", "binding_revision_id")
_CREDENTIAL_FREE_FIELDS = {"protocol", "target", "address", "port", "served_model"}
_SUPPORTED_PROTOCOLS = ("vllm_api_key_v1", "vllm_api_key_v2")


class LedgerError(RuntimeError):
    """The ledger cannot answer, so no generation may be written."""


def generation_from_head(head: Mapping[str, Any] | None) -> int:
    """The ledger's generation, or refuse.

    A missing row is not "generation 1": it means the instance has never been
    registered with this database, and writing a number there would point the
    gateway at a generation nobody prepared.
    """
    if head is None:
        raise LedgerError("the ledger has no head row for this instance")
    generation = head.get("current_generation")
    if type(generation) is not int or generation < 1:
        raise LedgerError("the ledger's current_generation is invalid")
    return generation


def with_generation(document: Mapping[str, Any], generation: int) -> dict[str, Any]:
    """The same endpoint document, targeting ``generation`` (or dynamic v2 head).

    Only this one field is derived. The address, port and binding revision are
    deployment inputs that the operator owns; they are carried through untouched so
    that a re-render cannot silently re-point the gateway.
    """
    target = document.get("target")
    if not isinstance(target, Mapping):
        raise LedgerError("the endpoint document has no target object")
    if document.get("protocol") == "vllm_api_key_v2":
        if "bearer_token" in document:
            raise LedgerError("vllm_api_key_v2 descriptors must not carry bearer_token")
        rewritten = dict(document)
        updated_target = dict(target)
        if updated_target.get("instance_generation") is None:
            updated_target.pop("instance_generation", None)
        else:
            updated_target["instance_generation"] = generation
        rewritten["target"] = updated_target
        return rewritten
    if "bearer_token" in document and disagreements(document, generation):
        raise LedgerError(
            "generation changes require a credential-free controlled input. "
            "Derive authentication for that generation before staging the final descriptor."
        )
    rewritten = dict(document)
    rewritten["target"] = {**target, "instance_generation": generation}
    return rewritten


def disagreements(document: Mapping[str, Any], generation: int) -> list[str]:
    """What the file says versus what the ledger says; empty when they agree."""
    target = document.get("target")
    if not isinstance(target, Mapping):
        return ["the endpoint document has no target object"]
    if document.get("protocol") == "vllm_api_key_v2":
        if "bearer_token" in document:
            return ["vllm_api_key_v2 descriptors must not carry bearer_token"]
        if target.get("instance_generation") is None:
            return []
    recorded = target.get("instance_generation")
    if type(recorded) is int and recorded == generation:
        return []
    return [
        f"target.instance_generation is {recorded!r}, the ledger's current_generation "
        f"for target.instance_id={target.get('instance_id')!r} is {generation}"
    ]


def check_report(
    *,
    path: Path,
    document: Mapping[str, Any],
    ledger_generation: int,
    disagreements: Sequence[str],
) -> dict[str, Any]:
    """The one-line JSON the scheduled check prints, in agreement and in drift.

    Authenticated v1 endpoints require a new credential after a generation change.
    """
    target = document.get("target")
    recorded = target.get("instance_generation") if isinstance(target, Mapping) else None
    instance_id = target.get("instance_id") if isinstance(target, Mapping) else None
    command = f"python3 deploy/cluster/render-endpoint.py --file {quote(str(path))}"
    repair = f"{command} && {command} --check"
    if document.get("protocol") != "vllm_api_key_v2" and (
        "bearer_token" in document
        or (isinstance(target, Mapping) and target.get("pool_id") in _REALTIME_POOLS)
    ):
        repair = (
            "verify the placement pins, render a credential-free input and derive authentication "
            f"for the ledger generation. Verify the final descriptor with {command} --check"
        )
    return {
        "event": "endpoint_generation_drift" if disagreements else "endpoint_generation_ok",
        "file": str(path),
        "instance_id": instance_id,
        "file_generation": recorded,
        "ledger_generation": ledger_generation,
        "problems": list(disagreements),
        "repair": repair,
    }


def _read_ledger_row(
    query: str, *, database_url: str, schema: str, instance_id: str
) -> Mapping[str, Any] | None:
    import psycopg  # imported here so the pure functions stay importable without a driver

    with psycopg.connect(database_url, autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        conn.execute("SELECT set_config('search_path', %s, false)", (f"{schema},pg_catalog",))
        return conn.execute(query, (instance_id,)).fetchone()


def read_ledger_generation(*, database_url: str, schema: str, instance_id: str) -> int:
    """Read the head generation for a batch endpoint."""
    row = _read_ledger_row(
        _GENERATION_QUERY, database_url=database_url, schema=schema, instance_id=instance_id
    )
    return generation_from_head(row)


def read_realtime_ledger_generation(
    *, database_url: str, schema: str, target: Mapping[str, Any]
) -> tuple[int, list[str]]:
    """Read the explicitly pinned instance's current generation and route from one snapshot."""
    head = _read_ledger_row(
        _REALTIME_HEAD_QUERY,
        database_url=database_url,
        schema=schema,
        instance_id=target["instance_id"],
    )
    if head is None:
        raise LedgerError("the ledger has no head row for this instance")
    return generation_from_head(head), [
        f"target.{field} disagrees with the ledger for the current generation"
        for field in _ROUTING_FIELDS
        if target.get(field) != head[field]
    ]


def _arguments(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Derive the gateway endpoint's instance generation from the ledger"
    )
    parser.add_argument("--file", required=True, type=Path, help="the endpoint JSON to read")
    parser.add_argument(
        "--check",
        action="store_true",
        help="answer whether the file agrees with the ledger; never write",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="coordination DSN; defaults to SPEECHNEXUS_DATABASE_URL",
    )
    parser.add_argument(
        "--schema",
        default=None,
        help=f"coordination schema; defaults to SPEECHNEXUS_DATABASE_SCHEMA or {DEFAULT_SCHEMA!r}",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print exactly one JSON line naming both generations, the instance and "
        "the repair command; meant for the scheduled check, which must fail loudly "
        "without a human reading prose",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    options = _arguments(sys.argv[1:] if argv is None else argv)
    database_url = options.database_url or os.environ.get("SPEECHNEXUS_DATABASE_URL")
    if not database_url:
        print(
            "no coordination DSN: pass --database-url or SPEECHNEXUS_DATABASE_URL",
            file=sys.stderr,
        )
        return 2
    schema = options.schema or os.environ.get("SPEECHNEXUS_DATABASE_SCHEMA") or DEFAULT_SCHEMA
    try:
        document = json.loads(options.file.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as _error:
        print(f"{options.file}: could not read endpoint JSON", file=sys.stderr)
        return 2
    if not isinstance(document, Mapping):
        print(f"{options.file}: the endpoint document must be a JSON object", file=sys.stderr)
        return 2
    target = document.get("target")
    if not isinstance(target, Mapping) or not target.get("instance_id"):
        print(f"{options.file}: no target.instance_id to look up", file=sys.stderr)
        return 2
    realtime = target.get("pool_id") in _REALTIME_POOLS
    routing_problems: list[str] = []
    try:
        if document.get("protocol") == "vllm_api_key_v2" and "bearer_token" in document:
            raise LedgerError("vllm_api_key_v2 descriptors must not carry bearer_token")
        if realtime:
            recorded = target.get("instance_generation")
            if (
                document.get("protocol") not in _SUPPORTED_PROTOCOLS
                or not isinstance(target["instance_id"], str)
                or (recorded is not None and (type(recorded) is not int or recorded < 1))
            ):
                raise LedgerError("invalid controlled realtime endpoint identity")
            generation, routing_problems = read_realtime_ledger_generation(
                database_url=database_url, schema=schema, target=target
            )
        else:
            generation = read_ledger_generation(
                database_url=database_url,
                schema=schema,
                instance_id=str(target["instance_id"]),
            )
    except LedgerError as error:
        print(f"{options.file}: {error}", file=sys.stderr)
        return 1
    except Exception:  # Driver diagnostics can contain connection parameters.
        print(f"{options.file}: the ledger is unreadable", file=sys.stderr)
        return 1
    problems = routing_problems + disagreements(document, generation)
    if options.check:
        if options.json:
            print(
                json.dumps(
                    check_report(
                        path=options.file,
                        document=document,
                        ledger_generation=generation,
                        disagreements=problems,
                    ),
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 1 if problems else 0
        for problem in problems:
            print(f"{options.file}: {problem}", file=sys.stderr)
        if problems:
            return 1
        print(f"{options.file}: instance_generation {generation} agrees with the ledger")
        return 0
    if routing_problems:
        for problem in routing_problems:
            print(f"{options.file}: {problem}", file=sys.stderr)
        return 1
    if realtime and (
        document.keys() != _CREDENTIAL_FREE_FIELDS
        or target.keys() - {"instance_id", "instance_generation", *_ROUTING_FIELDS}
    ):
        print(
            f"{options.file}: realtime generation requires a credential-free controlled input. "
            "Derive authentication for that generation before staging the final descriptor.",
            file=sys.stderr,
        )
        return 1
    try:
        rewritten = with_generation(document, generation)
    except LedgerError as error:
        print(f"{options.file}: {error}", file=sys.stderr)
        return 1
    options.file.write_text(
        json.dumps(rewritten, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    previous = target.get("instance_generation")
    print(f"{options.file}: instance_generation {previous!r} -> {generation} from the ledger")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
