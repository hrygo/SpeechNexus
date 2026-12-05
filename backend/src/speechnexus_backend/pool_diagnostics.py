"""Sanitize driver diagnostics for a named PostgreSQL connection pool."""

import logging


class PoolDiagnostics(logging.Filter):
    def __init__(self, pool_name: str, unavailable: str) -> None:
        super().__init__()
        self._pool_name = pool_name
        self._unavailable = unavailable

    def filter(self, record: logging.LogRecord) -> bool:
        if self._pool_name in record.getMessage():
            record.msg, record.args = self._unavailable, ()
            record.exc_info = record.exc_text = record.stack_info = None
        return True
