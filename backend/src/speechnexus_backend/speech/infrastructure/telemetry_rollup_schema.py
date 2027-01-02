"""Low-cardinality telemetry rollup and daily SLO window schema & grants (Wave 1 / PR-04).

Two bounded tables in the ``speech`` schema hold probe-filtered business traffic
aggregates so administration dashboards never depend on a second state authority
or fabricate synthetic telemetry:

* ``telemetry_minute_rollups`` — one row per ``(bucket_minute, pipeline_kind)``
  carrying request totals, audio duration, latency/TTFT/RTF sums, and 12 fixed
  histogram buckets for deterministic monotonic quantile interpolation.
* ``slo_daily_windows`` — one row per UTC ``day_key`` (``YYYY-MM-DD``) recording
  daily good/breach request counts and observed minutes. Days absent from this
  table (or with ``total_requests = 0``) are reported as ``missing``, never as
  ``100%``.

Narrow roles (registered in ``role_grants.json``):

* ``sn_admin_observability_reader`` — read-only ``SELECT`` across topology,
  binding, workspace, job, lease, and telemetry rollup relations.
* ``sn_telemetry_writer`` — ``SELECT``, explicit column-scoped ``INSERT``, and
  explicit column-scoped ``UPDATE`` on ``telemetry_minute_rollups`` and
  ``slo_daily_windows`` only (``DELETE`` is denied).
"""

from __future__ import annotations

from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name

TELEMETRY_MINUTE_ROLLUPS_TABLE = "telemetry_minute_rollups"
SLO_DAILY_WINDOWS_TABLE = "slo_daily_windows"

TELEMETRY_PIPELINE_KINDS: tuple[str, ...] = (
    "sync_asr",
    "async_file_asr",
    "sync_tts",
    "voice_craft",
    "realtime_stream",
)

LATENCY_HISTOGRAM_COLUMNS: tuple[str, ...] = (
    "lat_le_50_ms",
    "lat_le_100_ms",
    "lat_le_200_ms",
    "lat_le_350_ms",
    "lat_le_500_ms",
    "lat_le_750_ms",
    "lat_le_1000_ms",
    "lat_le_1500_ms",
    "lat_le_2500_ms",
    "lat_le_5000_ms",
    "lat_le_10000_ms",
    "lat_gt_10000_ms",
)

TELEMETRY_MINUTE_ROLLUP_COLUMN_DEFINITIONS: tuple[tuple[str, str], ...] = (
    ("bucket_minute", "BIGINT NOT NULL CHECK (bucket_minute >= 0)"),
    (
        "pipeline_kind",
        'VARCHAR(32) COLLATE "C" NOT NULL CHECK (pipeline_kind IN '
        "('sync_asr', 'async_file_asr', 'sync_tts', 'voice_craft', 'realtime_stream'))",
    ),
    ("total_requests", "BIGINT NOT NULL DEFAULT 0 CHECK (total_requests >= 0)"),
    ("succeeded_requests", "BIGINT NOT NULL DEFAULT 0 CHECK (succeeded_requests >= 0)"),
    ("failed_requests", "BIGINT NOT NULL DEFAULT 0 CHECK (failed_requests >= 0)"),
    ("retried_requests", "BIGINT NOT NULL DEFAULT 0 CHECK (retried_requests >= 0)"),
    ("audio_duration_ms", "BIGINT NOT NULL DEFAULT 0 CHECK (audio_duration_ms >= 0)"),
    ("latency_sum_ms", "BIGINT NOT NULL DEFAULT 0 CHECK (latency_sum_ms >= 0)"),
    ("ttft_sum_ms", "BIGINT NOT NULL DEFAULT 0 CHECK (ttft_sum_ms >= 0)"),
    ("ttft_count", "BIGINT NOT NULL DEFAULT 0 CHECK (ttft_count >= 0)"),
    ("rtf_ppm_sum", "BIGINT NOT NULL DEFAULT 0 CHECK (rtf_ppm_sum >= 0)"),
    ("rtf_count", "BIGINT NOT NULL DEFAULT 0 CHECK (rtf_count >= 0)"),
    *((col, f"BIGINT NOT NULL DEFAULT 0 CHECK ({col} >= 0)") for col in LATENCY_HISTOGRAM_COLUMNS),
)

TELEMETRY_MINUTE_ROLLUP_COLUMNS: tuple[str, ...] = tuple(
    name for name, _ in TELEMETRY_MINUTE_ROLLUP_COLUMN_DEFINITIONS
)
TELEMETRY_MINUTE_ROLLUP_INSERT_COLUMNS: tuple[str, ...] = tuple(
    sorted(TELEMETRY_MINUTE_ROLLUP_COLUMNS)
)
TELEMETRY_MINUTE_ROLLUP_UPDATE_COLUMNS: tuple[str, ...] = tuple(
    sorted(
        col
        for col in TELEMETRY_MINUTE_ROLLUP_COLUMNS
        if col not in ("bucket_minute", "pipeline_kind")
    )
)

SLO_DAILY_WINDOW_COLUMN_DEFINITIONS: tuple[tuple[str, str], ...] = (
    ("day_key", 'VARCHAR(10) COLLATE "C" NOT NULL CHECK (length(day_key) = 10)'),
    ("total_requests", "BIGINT NOT NULL DEFAULT 0 CHECK (total_requests >= 0)"),
    ("good_requests", "BIGINT NOT NULL DEFAULT 0 CHECK (good_requests >= 0)"),
    ("breach_requests", "BIGINT NOT NULL DEFAULT 0 CHECK (breach_requests >= 0)"),
    ("observed_minutes", "BIGINT NOT NULL DEFAULT 0 CHECK (observed_minutes BETWEEN 0 AND 1440)"),
    ("updated_at_us", "BIGINT NOT NULL CHECK (updated_at_us >= 0)"),
)

SLO_DAILY_WINDOW_COLUMNS: tuple[str, ...] = tuple(
    name for name, _ in SLO_DAILY_WINDOW_COLUMN_DEFINITIONS
)
SLO_DAILY_WINDOW_INSERT_COLUMNS: tuple[str, ...] = tuple(sorted(SLO_DAILY_WINDOW_COLUMNS))
SLO_DAILY_WINDOW_UPDATE_COLUMNS: tuple[str, ...] = tuple(
    sorted(col for col in SLO_DAILY_WINDOW_COLUMNS if col != "day_key")
)

ADMIN_OBSERVABILITY_READABLE_TABLES: tuple[str, ...] = (
    "admission_leases",
    "engine_instances",
    "execution_stop_evidence",
    "host_nodes",
    "resource_pools",
    "runtime_instance_heads",
    SLO_DAILY_WINDOWS_TABLE,
    "speech_binding_families",
    "speech_binding_revisions",
    "speech_jobs",
    "speech_publication_heads",
    "speech_publication_retirements",
    "speech_publications",
    "speech_workspaces",
    "submit_intents",
    TELEMETRY_MINUTE_ROLLUPS_TABLE,
    "workspace_quotas",
)

TELEMETRY_ROLLUP_DDL: tuple[str, ...] = (
    f"CREATE TABLE IF NOT EXISTS {TELEMETRY_MINUTE_ROLLUPS_TABLE} (\n    "
    + ",\n    ".join(
        f"{name} {definition}" for name, definition in TELEMETRY_MINUTE_ROLLUP_COLUMN_DEFINITIONS
    )
    + ",\n    PRIMARY KEY (bucket_minute, pipeline_kind)"
    + ",\n    CHECK (succeeded_requests + failed_requests <= total_requests)"
    + "\n)",
    f"CREATE INDEX IF NOT EXISTS idx_telemetry_minute_rollups_pipeline_bucket "
    f"ON {TELEMETRY_MINUTE_ROLLUPS_TABLE} (pipeline_kind, bucket_minute)",
    f"CREATE TABLE IF NOT EXISTS {SLO_DAILY_WINDOWS_TABLE} (\n    "
    + ",\n    ".join(
        f"{name} {definition}" for name, definition in SLO_DAILY_WINDOW_COLUMN_DEFINITIONS
    )
    + ",\n    PRIMARY KEY (day_key)"
    + ",\n    CHECK (good_requests + breach_requests <= total_requests)"
    + "\n)",
)


def admin_observability_reader_grants(schema: str, role: str) -> tuple[str, ...]:
    """Read-only SELECT privileges for ``sn_admin_observability_reader``."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
        *(
            f'GRANT SELECT ON "{schema}".{table} TO "{role}"'
            for table in ADMIN_OBSERVABILITY_READABLE_TABLES
        ),
    )


def telemetry_rollup_writer_grants(schema: str, role: str) -> tuple[str, ...]:
    """Column-scoped privileges for ``sn_telemetry_writer`` (zero DELETE/DDL)."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
        f'GRANT SELECT ON "{schema}".{TELEMETRY_MINUTE_ROLLUPS_TABLE} TO "{role}"',
        f"GRANT INSERT ({', '.join(TELEMETRY_MINUTE_ROLLUP_INSERT_COLUMNS)}) "
        f'ON "{schema}".{TELEMETRY_MINUTE_ROLLUPS_TABLE} TO "{role}"',
        f"GRANT UPDATE ({', '.join(TELEMETRY_MINUTE_ROLLUP_UPDATE_COLUMNS)}) "
        f'ON "{schema}".{TELEMETRY_MINUTE_ROLLUPS_TABLE} TO "{role}"',
        f'GRANT SELECT ON "{schema}".{SLO_DAILY_WINDOWS_TABLE} TO "{role}"',
        f"GRANT INSERT ({', '.join(SLO_DAILY_WINDOW_INSERT_COLUMNS)}) "
        f'ON "{schema}".{SLO_DAILY_WINDOWS_TABLE} TO "{role}"',
        f"GRANT UPDATE ({', '.join(SLO_DAILY_WINDOW_UPDATE_COLUMNS)}) "
        f'ON "{schema}".{SLO_DAILY_WINDOWS_TABLE} TO "{role}"',
    )


__all__ = [
    "ADMIN_OBSERVABILITY_READABLE_TABLES",
    "LATENCY_HISTOGRAM_COLUMNS",
    "SLO_DAILY_WINDOWS_TABLE",
    "SLO_DAILY_WINDOW_COLUMNS",
    "SLO_DAILY_WINDOW_COLUMN_DEFINITIONS",
    "SLO_DAILY_WINDOW_INSERT_COLUMNS",
    "SLO_DAILY_WINDOW_UPDATE_COLUMNS",
    "TELEMETRY_MINUTE_ROLLUPS_TABLE",
    "TELEMETRY_MINUTE_ROLLUP_COLUMNS",
    "TELEMETRY_MINUTE_ROLLUP_COLUMN_DEFINITIONS",
    "TELEMETRY_MINUTE_ROLLUP_INSERT_COLUMNS",
    "TELEMETRY_MINUTE_ROLLUP_UPDATE_COLUMNS",
    "TELEMETRY_PIPELINE_KINDS",
    "TELEMETRY_ROLLUP_DDL",
    "admin_observability_reader_grants",
    "telemetry_rollup_writer_grants",
]
