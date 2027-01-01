"""Explicit owner-only migration command, separate from application startup (WS-3 / S1.3).

Applies ``SET LOCAL lock_timeout = '3000ms'; SET LOCAL statement_timeout = '30000ms';``
inside each migration transaction (via ``migrations/env.py``) and bounds lock contention
retries on PostgreSQL SQLSTATE ``55P03`` (``LockNotAvailable``) to ``1s -> 2s -> 4s``
(at most 3 retries) while failing immediately on any other DDL error.
"""

from __future__ import annotations

import argparse
import logging
import time
from collections.abc import Callable, Sequence
from importlib.resources import files

from alembic import command
from alembic.config import Config

from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_portable_sql.vendor import psycopg

_LOG = logging.getLogger(__name__)

DEFAULT_LOCK_TIMEOUT_MS = 3000
DEFAULT_STATEMENT_TIMEOUT_MS = 30000
LOCK_RETRY_BACKOFFS_SECONDS: tuple[float, ...] = (1.0, 2.0, 4.0)


def is_lock_not_available_error(error: BaseException) -> bool:
    """Return True if ``error`` or its wrapped DB-API cause is SQLSTATE ``55P03``."""
    visited: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if isinstance(current, psycopg.errors.LockNotAvailable):
            return True
        orig = getattr(current, "orig", None)
        if isinstance(orig, BaseException) and id(orig) not in visited:
            if isinstance(orig, psycopg.errors.LockNotAvailable):
                return True
            current = orig
            continue
        current = current.__cause__ or current.__context__
    return False


def run_upgrade_with_lock_retry(
    upgrade_fn: Callable[[], None],
    *,
    backoffs: Sequence[float] = LOCK_RETRY_BACKOFFS_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Execute ``upgrade_fn`` with bounded ``1s -> 2s -> 4s`` retries on ``55P03`` only."""
    max_retries = len(backoffs)
    attempt = 0
    while True:
        try:
            upgrade_fn()
            return
        except Exception as exc:
            if not is_lock_not_available_error(exc) or attempt >= max_retries:
                raise
            delay = float(backoffs[attempt])
            attempt += 1
            _LOG.warning(
                "Migration encountered lock_not_available (55P03); retry %d/%d in %.1fs",
                attempt,
                max_retries,
                delay,
            )
            sleep_fn(delay)


def upgrade_head(
    *,
    schema: str = "speech",
    lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
    backoffs: Sequence[float] = LOCK_RETRY_BACKOFFS_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Build Alembic config with bounded timeouts and upgrade ``schema`` to ``head``."""
    config = Config()
    config.set_main_option("script_location", str(files(__package__).joinpath("migrations")))
    config.attributes["schema"] = checked_sql_name(schema)
    config.attributes["lock_timeout_ms"] = lock_timeout_ms
    config.attributes["statement_timeout_ms"] = statement_timeout_ms
    run_upgrade_with_lock_retry(
        lambda: command.upgrade(config, "head"),
        backoffs=backoffs,
        sleep_fn=sleep_fn,
    )


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema", default="speech")
    args = parser.parse_args(list(argv) if argv is not None else None)
    upgrade_head(schema=args.schema)


if __name__ == "__main__":
    main()
