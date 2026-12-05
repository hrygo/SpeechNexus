"""The compare-and-clear write for the original Gateway submit command."""


def submit_command_tombstone_sql(
    *, at: str = "?", job: str = "?", evidence: str = "?", submit: str = "?", version: str = "?"
) -> str:
    """Accept SQL placeholders from a caller, never request values."""
    return (
        f"UPDATE submit_intents SET request_document = NULL, command_redacted_at_us = {at}, "
        f"command_deletion_job_id = {job}, command_deletion_evidence_digest = {evidence}, "
        f"updated_at_us = {at}, version = version + 1 "
        f"WHERE submit_intent_id = {submit} AND version = {version} "
        "AND request_document IS NOT NULL AND command_redacted_at_us IS NULL "
        "AND command_deletion_job_id IS NULL AND command_deletion_evidence_digest IS NULL"
    )
