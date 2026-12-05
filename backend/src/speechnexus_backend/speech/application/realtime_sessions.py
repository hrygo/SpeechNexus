"""Normalize the session scope before handing a command to its durable owner."""

from copy import deepcopy
from typing import Any

from speechnexus_backend.speech.domain.public_jobs import canonical_digest, idempotency_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    CancelMode,
    RealtimeSession,
    RealtimeSessionStore,
    SessionCreateIntent,
    SessionRejectedError,
)

_DEFAULT_CONNECT_TTL_SECONDS = 30


class RealtimeSessions:
    """All hosts of the deployment use one scoped authority for pre-admission sessions."""

    def __init__(
        self, store: RealtimeSessionStore, *, deployment_id: str, default_workspace_id: str
    ) -> None:
        self._store = store
        self._deployment_id = deployment_id
        self._default_workspace_id = default_workspace_id

    def create(self, request: dict[str, Any], key: str | None) -> RealtimeSession:
        """Receive a schema-validated request. Resolution is delegated only for a new key."""
        explicit = deepcopy(request)
        workspace = explicit.get("workspace_id", self._default_workspace_id)
        explicit["workspace_id"] = workspace
        expires_in_s = int(explicit.get("expires_in_s", _DEFAULT_CONNECT_TTL_SECONDS))
        explicit["expires_in_s"] = expires_in_s
        try:
            digest = canonical_digest(explicit)
        except ValueError:
            raise SessionRejectedError("invalid_realtime_request") from None
        return self._store.create(
            SessionCreateIntent(
                self._deployment_id,
                workspace,
                idempotency_digest(key) if key is not None else None,
                digest,
                expires_in_s,
                explicit,
            )
        )

    def get(self, session_id: str) -> RealtimeSession:
        return self._store.get(self._deployment_id, session_id)

    def cancel(self, session_id: str, mode: CancelMode, key: str | None) -> RealtimeSession:
        return self._store.cancel(
            self._deployment_id,
            session_id,
            mode,
            idempotency_digest(key) if key is not None else None,
        )
