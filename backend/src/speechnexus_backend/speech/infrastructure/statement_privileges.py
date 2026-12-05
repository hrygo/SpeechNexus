"""Derive PostgreSQL column privileges from fixed coordination statements."""

from __future__ import annotations

from typing import Literal

from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_portable_sql.vendor import sql

_COLUMN_PRIVILEGE = {
    "SELECT": sql.SQL("GRANT SELECT ({}) ON {} TO {}"),
    "INSERT": sql.SQL("GRANT INSERT ({}) ON {} TO {}"),
    "UPDATE": sql.SQL("GRANT UPDATE ({}) ON {} TO {}"),
}


def selected_columns(statement: str) -> tuple[str, ...]:
    projection, separator, _ = statement.partition(" FROM ")
    if not separator or not projection.startswith("SELECT "):
        raise ValueError("Expected a fixed SELECT column list")
    return tuple(checked_sql_name(column.strip()) for column in projection[7:].split(","))


def inserted_columns(statement: str) -> tuple[str, ...]:
    table, _, rest = statement.partition(" (")
    projection, separator, _ = rest.partition(") VALUES (")
    if not separator or not table.startswith("INSERT INTO "):
        raise ValueError("Expected a fixed INSERT column list")
    return tuple(checked_sql_name(column.strip()) for column in projection.split(","))


def assigned_columns(statement: str) -> tuple[str, ...]:
    table, _, rest = statement.partition(" SET ")
    assignments, separator, _ = rest.partition(" WHERE ")
    if not separator or not table.startswith("UPDATE "):
        raise ValueError("Expected a fixed UPDATE column list")
    components = [assignment.strip().partition(" = ") for assignment in assignments.split(",")]
    if not all(separator and value for _, separator, value in components):
        raise ValueError("Expected explicit UPDATE assignments")
    return tuple(checked_sql_name(column) for column, _, _ in components)


def column_privilege(
    schema: str,
    role: str,
    operation: Literal["SELECT", "INSERT", "UPDATE"],
    table: str,
    columns: tuple[str, ...],
) -> str:
    return (
        _COLUMN_PRIVILEGE[operation]
        .format(
            sql.SQL(", ").join(sql.Identifier(column) for column in columns),
            sql.Identifier(schema, table),
            sql.Identifier(role),
        )
        .as_string()
    )
