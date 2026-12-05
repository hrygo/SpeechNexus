"""Deployment declarations for the receipt reader and dedicated append role."""

from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_backend.speech.infrastructure.readiness_renewal_schema import (
    READINESS_RENEWAL_COLUMNS,
    READINESS_RENEWAL_READ_COLUMNS,
    READINESS_RENEWAL_TABLE,
)
from speechnexus_backend.speech.infrastructure.readiness_void_schema import READINESS_VOID_TABLE

_LOCK_TABLES = (
    "resource_pools",
    "host_nodes",
    "runtime_instance_heads",
    "engine_instances",
    "runtime_instance_intents",
)


def readiness_renewal_reader_grant(schema: str, role: str) -> str:
    schema, role = map(checked_sql_name, (schema, role))
    columns = ", ".join(READINESS_RENEWAL_READ_COLUMNS)
    return f'GRANT SELECT ({columns}) ON "{schema}".{READINESS_RENEWAL_TABLE} TO "{role}"'


def readiness_renewal_writer_grants(schema: str, role: str) -> tuple[str, ...]:
    """Allow locking the original facts and appending a receipt under a separate role."""
    schema, role = map(checked_sql_name, (schema, role))
    columns = ", ".join(READINESS_RENEWAL_COLUMNS)
    return (
        f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
        f'GRANT SELECT, UPDATE (version) ON "{schema}".'
        + f', "{schema}".'.join(_LOCK_TABLES)
        + f' TO "{role}"',
        f'GRANT SELECT ON "{schema}".{READINESS_VOID_TABLE}, "{schema}".coordination_outbox '
        + f'TO "{role}"',
        f'GRANT SELECT, INSERT ({columns}) ON "{schema}".{READINESS_RENEWAL_TABLE} TO "{role}"',
    )
