"""Portable schema for append-only runtime readiness receipts."""

READINESS_RENEWAL_TABLE = "engine_readiness_renewals"
_COLUMN_DEFINITIONS = (
    ("target_node_id", 'VARCHAR(128) COLLATE "C" NOT NULL'),
    ("initial_prepare_intent_id", 'VARCHAR(128) COLLATE "C" NOT NULL'),
    ("renewal_id", 'VARCHAR(128) COLLATE "C" NOT NULL'),
    ("instance_id", 'VARCHAR(128) COLLATE "C" NOT NULL'),
    ("instance_generation", "BIGINT NOT NULL"),
    ("renewal_seq", "BIGINT NOT NULL"),
    ("previous_receipt_digest", "VARCHAR(71) NOT NULL"),
    ("request_digest", "VARCHAR(71) NOT NULL"),
    ("request_document", "TEXT NOT NULL"),
    ("receipt_document", "TEXT NOT NULL"),
    ("verified_at_us", "BIGINT NOT NULL"),
)
READINESS_RENEWAL_COLUMNS = tuple(name for name, _ in _COLUMN_DEFINITIONS)
READINESS_RENEWAL_READ_COLUMNS = tuple(
    name for name in READINESS_RENEWAL_COLUMNS if name not in {"request_document", "request_digest"}
)
READINESS_RENEWAL_DDL = (
    f"CREATE TABLE IF NOT EXISTS {READINESS_RENEWAL_TABLE} ("
    + ", ".join(f"{name} {definition}" for name, definition in _COLUMN_DEFINITIONS)
    + ", PRIMARY KEY (target_node_id, initial_prepare_intent_id, renewal_id)"
    + ", UNIQUE (instance_id, instance_generation, renewal_seq)"
    + ", FOREIGN KEY (target_node_id, initial_prepare_intent_id)"
    + " REFERENCES runtime_instance_intents (target_node_id, intent_id)"
    + ", FOREIGN KEY (instance_id, instance_generation)"
    + " REFERENCES engine_instances (instance_id, instance_generation)"
    + ", CHECK (instance_generation >= 1 AND renewal_seq >= 1 AND verified_at_us >= 1))"
)
