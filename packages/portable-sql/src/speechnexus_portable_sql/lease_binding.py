"""Resolve a stage's binding from the instance generation pinned by its lease."""

LEASE_INSTANCE_BINDING_COLUMNS = ("instance_id", "instance_generation", "binding_revision_id")

# The lease's foreign key pins this historical generation, even after the head advances.
JOIN_LEASE_INSTANCE = (
    "JOIN engine_instances AS engine "
    "ON engine.instance_id = l.instance_id AND engine.instance_generation = l.instance_generation"
)
