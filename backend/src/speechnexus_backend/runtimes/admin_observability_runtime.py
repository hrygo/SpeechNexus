"""Optional standalone runtime wiring for admin observability reads when not multiplexed."""

from __future__ import annotations

import uuid

from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.admin_observability import (
    AdminObservabilityService,
)
from speechnexus_backend.speech.infrastructure.admin_observability_postgres import (
    PostgresAdminObservabilityReads,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool, speech_pool


class AdminObservabilityRuntime:
    """Own a bounded read-only pool when running outside multiplexed ``sn_api_mux``."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool: SpeechPool | None = None
        self._service: AdminObservabilityService | None = None

    @property
    def service(self) -> AdminObservabilityService | None:
        return self._service

    def start(self) -> None:
        url = self._settings.admin_observability_reader_database_url
        if url is None:
            return
        pool = speech_pool(
            url.get_secret_value(),
            schema=self._settings.database_schema,
            max_size=self._settings.admin_observability_read_concurrency,
            name="speech-admin-obs-" + uuid.uuid4().hex,
        )
        self._pool = pool
        pool.open()
        self._service = AdminObservabilityService(
            PostgresAdminObservabilityReads(
                pool,
                timeout_seconds=self._settings.admin_observability_read_timeout_seconds,
            )
        )

    def close(self) -> None:
        self._service = None
        if self._pool is not None:
            self._pool.close()
            self._pool = None
