"""One complete recipe through a single transaction port; no compensation chain."""

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Protocol

from speechnexus_backend.speech.domain.admission import (
    AdmissionIdentity,
    AdmissionResult,
    AdmitRecipe,
)

_LOGGER = logging.getLogger(__name__)


class AdmissionTransactions(Protocol):
    def admit_recipe(self, command: AdmitRecipe) -> AdmissionResult: ...

    def query_admission(
        self, identity: AdmissionIdentity, *, request_digest: str | None = None
    ) -> AdmissionResult: ...


class AdmissionService:
    def __init__(self, transactions: AdmissionTransactions) -> None:
        self._transactions = transactions

    def admit(self, command: AdmitRecipe) -> AdmissionResult:
        return self._transactions.admit_recipe(command)

    def admit_with_quota_refresh(
        self, command: AdmitRecipe, read_quota_version: Callable[[], int]
    ) -> AdmissionResult:
        """Allow one quota-only refresh after a confirmed transaction rollback."""
        result = self.admit(command)
        if (result.outcome, result.error_code) != ("conflict", "version_conflict"):
            return result
        request = command.request
        quota_version = read_quota_version()
        if quota_version <= request.expected_quota_version:
            return result
        refreshed = replace(command, request=replace(request, expected_quota_version=quota_version))
        _LOGGER.info(
            "Refreshing admission quota version for operation=%s", request.identity.operation_id
        )
        return self.admit(refreshed)

    def query(
        self, identity: AdmissionIdentity, *, request_digest: str | None = None
    ) -> AdmissionResult:
        return self._transactions.query_admission(identity, request_digest=request_digest)
