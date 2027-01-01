"""PostgreSQL read-only ``sn_gateway_query`` adapter for ``LedgerGenerationProjector`` (S2.1)."""

from __future__ import annotations

import time
from typing import Any, Final, cast

from speechnexus_gateway.application.generation_projector import LedgerGenerationHead
from speechnexus_gateway.domain.submission import (
    SubmissionStoreError,
    SubmissionStoreUnavailableError,
)
from speechnexus_gateway.infrastructure.postgres_pool import GatewayPool
from speechnexus_gateway.infrastructure.reader_authority import (
    ExecutionReaderTarget,
    read_execution_reader_target,
)
from speechnexus_gateway.infrastructure.submit_sql import SubmitCursor
from speechnexus_portable_sql.vendor import PoolClosed, PoolTimeout, TooManyRequests, psycopg

_SELECT_INSTANCE_GENERATION_HEAD: Final = (
    "SELECT h.instance_id, h.current_generation, e.binding_revision_id "
    "FROM runtime_instance_heads AS h "
    "JOIN engine_instances AS e "
    "ON e.instance_id = h.instance_id AND e.instance_generation = h.current_generation "
    "WHERE h.instance_id = ?"
)


class _BudgetExpiredError(Exception):
    pass


class PostgresGenerationHeadReader:
    """Read-only ``sn_gateway_query`` adapter for ``LedgerGenerationProjector``."""

    def __init__(
        self,
        pool: GatewayPool,
        *,
        timeout_seconds: float = 3.0,
        expected_target: ExecutionReaderTarget | None = None,
    ) -> None:
        if not 0 < timeout_seconds <= 30:
            raise ValueError("generation head reader requires a bounded timeout")
        if expected_target is not None and not isinstance(expected_target, ExecutionReaderTarget):
            raise ValueError("generation head reader requires a verified target")
        self._pool = pool
        self._timeout_seconds = timeout_seconds
        self._expected_target = expected_target

    def read_head(self, instance_id: str) -> LedgerGenerationHead | None:
        deadline = time.monotonic() + self._timeout_seconds
        try:
            with self._pool.connection(timeout=self._timeout_seconds) as connection:
                if time.monotonic() >= deadline:
                    raise _BudgetExpiredError
                connection.execute("SET TRANSACTION READ ONLY")
                with connection.cursor() as raw:
                    cursor = cast(SubmitCursor, raw)
                    if self._expected_target is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise _BudgetExpiredError
                        cursor.execute(
                            "SELECT set_config('statement_timeout', ?, true)",
                            (str(max(1, int(remaining * 1000))),),
                        )
                        if (
                            read_execution_reader_target(
                                cursor, self._expected_target.schema_name
                            ).target
                            != self._expected_target
                        ):
                            raise SubmissionStoreError("execution reader target changed")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _BudgetExpiredError
                    cursor.execute(
                        "SELECT set_config('statement_timeout', ?, true)",
                        (str(max(1, int(remaining * 1000))),),
                    )
                    cursor.execute(_SELECT_INSTANCE_GENERATION_HEAD, (instance_id,))
                    rows: list[dict[str, Any]] = cursor.fetchall()
                    if time.monotonic() >= deadline:
                        raise _BudgetExpiredError
            if not rows:
                return None
            if len(rows) != 1:
                raise SubmissionStoreError("duplicate generation head rows")
            row = rows[0]
            generation = row["current_generation"]
            binding_revision_id = row["binding_revision_id"]
            if (
                row["instance_id"] != instance_id
                or type(generation) is not int
                or generation < 1
                or not isinstance(binding_revision_id, str)
                or not binding_revision_id
            ):
                raise SubmissionStoreError("invalid generation head row")
            return LedgerGenerationHead(
                instance_id=instance_id,
                current_generation=generation,
                binding_revision_id=binding_revision_id,
            )
        except PoolClosed, PoolTimeout, TooManyRequests, _BudgetExpiredError, psycopg.Error:
            raise SubmissionStoreUnavailableError(
                "generation projection query store is unavailable"
            ) from None
