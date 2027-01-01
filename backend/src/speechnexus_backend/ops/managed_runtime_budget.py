"""Record a measured change to one existing managed runtime budget."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

from speechnexus_backend.speech.domain.capacity import PhysicalResources
from speechnexus_backend.speech.domain.runtime_intents import RuntimeCapacityBudget, RuntimeIdentity
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    require_non_owner_runtime_role,
    speech_pool,
)
from speechnexus_backend.speech.infrastructure.runtime_budget_amendment import (
    BudgetAmendment,
    BudgetProcessIdentity,
    NativeBudgetObservation,
    PostgresRuntimeBudgetAmendments,
)
from speechnexus_backend.speech.infrastructure.runtime_codec import _sha
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import prepare_observation
from speechnexus_backend.speech.infrastructure.transcription_recipe import (
    nonfinite,
    private_file,
    unique_pairs,
)
from speechnexus_portable_sql.vendor import (
    PoolClosed,
    PoolTimeout,
    TooManyRequests,
    conninfo_to_dict,
    psycopg,
)

_DATABASE_URL = "SPEECHNEXUS_MANAGED_BUDGET_DATABASE_URL"


def _document(path: Path) -> dict[str, Any]:
    body = json.loads(
        private_file(path, 16_384), object_pairs_hook=unique_pairs, parse_constant=nonfinite
    )
    if not isinstance(body, dict):
        raise ValueError("Budget input must be a JSON object")
    return body


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-schema", required=True)
    parser.add_argument("--amendment", type=Path, required=True)
    parser.add_argument("--native-observation", type=Path, required=True)
    parser.add_argument("--query-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        request = _document(args.amendment)
        request["identity"] = RuntimeIdentity(**request["identity"])
        data = request["budget"]
        request["budget"] = RuntimeCapacityBudget(
            steady=PhysicalResources(**data["steady"]),
            per_slot=PhysicalResources(**data["per_slot"]),
        )
        amendment = BudgetAmendment(**request)
        sample = _document(args.native_observation)
        first = prepare_observation(sample.pop("original_observation"))
        if first.observation.identity != amendment.identity:
            raise ValueError("The sample belongs to another prepare")
        sample["original_observation_digest"] = _sha(first.semantic_document)
        sample["expected"] = BudgetProcessIdentity(**sample["expected"])
        sample["observed"] = BudgetProcessIdentity(**sample["observed"])
        native = NativeBudgetObservation(**sample)
        dsn = os.environ[_DATABASE_URL]
        info = conninfo_to_dict(dsn)
        if not (
            info.get("user") and info.get("dbname") and (info.get("host") or info.get("hostaddr"))
        ):
            raise ValueError("Configure the dedicated budget role")
        with closing(speech_pool(dsn, schema=args.database_schema, max_size=1)) as pool:
            pool.open()
            with pool.connection() as connection:
                connection.execute("SET TRANSACTION READ ONLY")
                connection.execute("SELECT set_config('statement_timeout', '3000', true)")
                require_non_owner_runtime_role(connection, args.database_schema)
            store = PostgresRuntimeBudgetAmendments(pool)
            result = (
                store.query(amendment, native)
                if args.query_only
                else store.commit(amendment, native)
            )
    except KeyError, OSError, TypeError, ValueError, RecursionError:
        print("managed_budget_configuration_invalid")
        return 2
    except psycopg.Error, PoolClosed, PoolTimeout, TooManyRequests:
        print("managed_budget_storage_unavailable")
        return 3
    print(
        json.dumps(
            {
                "outcome": result.outcome,
                "revision_id": amendment.revision_id,
                "error_code": result.error_code,
            }
        )
    )
    return 0 if result.outcome in ("committed", "replayed") else 3


if __name__ == "__main__":
    raise SystemExit(main())
