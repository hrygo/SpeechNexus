"""Read independent source records and a consistent PostgreSQL recovery snapshot."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from speechnexus_portable_sql.psycopg_driver import PortableConnection
from speechnexus_portable_sql.psycopg_driver import connect as portable_connect
from speechnexus_portable_sql.vendor import dict_row

_WATERMARK = """
    SELECT system_identifier, timeline_id,
        CASE WHEN pg_is_in_recovery() THEN pg_last_wal_replay_lsn()
            ELSE pg_current_wal_flush_lsn() END AS lsn
    FROM pg_control_system(), pg_control_checkpoint()
"""


class RestoreError(Exception):
    """Expected refusal with a message that contains no connection details."""


def _lsn_position(value: str) -> int:
    high, low = value.split("/")
    return (int(high, 16) << 32) | int(low, 16)


@dataclass(frozen=True, slots=True)
class RestorePoint:
    schema: str
    system_identifier: str
    timeline: int
    lsn: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", self.schema):
            raise ValueError("invalid PostgreSQL schema")
        if not (
            re.fullmatch(r"[1-9][0-9]{0,19}", self.system_identifier)
            and type(self.timeline) is int
            and 0 < self.timeline < 2**32
            and re.fullmatch(r"[0-9A-Fa-f]{1,8}/[0-9A-Fa-f]{1,8}", self.lsn)
            and _lsn_position(self.lsn) > 0
        ):
            raise ValueError("invalid source system identifier, timeline or WAL LSN")


def restore_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RestoreError(f"Set {name} for the restore check")
    return value


def read_source_record(
    path: Path, *, record_format: str, description: str
) -> tuple[dict[str, Any], RestorePoint]:
    try:
        source = json.loads(path.read_bytes())
        if not isinstance(source, dict) or source.get("format") != record_format:
            raise ValueError("Invalid source record format")
        point = RestorePoint(**source["point"])
    except OSError, TypeError, ValueError, KeyError:
        raise RestoreError(f"Unable to read the independent source {description} record") from None
    return source, point


@contextmanager
def verified_database(point: RestorePoint) -> Iterator[PortableConnection]:
    with portable_connect(
        restore_env("SPEECHNEXUS_RESTORE_DATABASE_URL"),
        connect_timeout=5,
        options="-c statement_timeout=5000",
        row_factory=dict_row,
    ) as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        connection.execute(
            "SELECT pg_catalog.set_config('search_path', ?, true)",
            (f"pg_catalog,{point.schema},pg_temp",),
        )
        watermark = connection.execute(_WATERMARK).fetchone()
        if (
            watermark is None
            or str(watermark["system_identifier"]) != point.system_identifier
            or watermark["timeline_id"] != point.timeline
            or not isinstance(watermark["lsn"], str)
            or _lsn_position(watermark["lsn"]) < _lsn_position(point.lsn)
        ):
            raise RestoreError("Restore database does not reach the specified source WAL watermark")
        yield connection
