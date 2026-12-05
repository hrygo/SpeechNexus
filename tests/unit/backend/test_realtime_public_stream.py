"""Cancellation preserves the identity and ordering of realtime admission cleanup."""

import asyncio
from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import Mock

import pytest

from speechnexus_backend.speech.application.realtime_public_stream import RealtimePublicStream
from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeSession,
    SessionConflictError,
    SessionPlan,
)


async def test_cancelled_handshake_reconciles_the_original_reservation_after_its_write() -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    allow_commit = Event()
    committed = Event()
    store = Mock()
    gateway = Mock()

    def reserve(*address: str) -> Mock:
        loop.call_soon_threadsafe(started.set)
        assert allow_commit.wait(3)
        committed.set()
        return Mock()

    def disconnect(*address: str) -> None:
        if not committed.is_set():
            raise SessionConflictError

    store.reserve_connection.side_effect = reserve
    store.request_disconnect.side_effect = disconnect
    service = RealtimePublicStream(store=store, deployment_id="deployment", gateway=gateway)
    now = datetime.now(UTC)
    session = RealtimeSession(
        "session",
        "deployment",
        "workspace",
        now,
        now + timedelta(minutes=1),
        SessionPlan({}, {}, {"task_kind": "asr_realtime", "stage_roles": ["asr_review"]}),
        "created",
    )

    async def handshake() -> None:
        async with service.open(session):
            pytest.fail("A cancelled handshake must not open a Gateway stream")

    task = asyncio.create_task(handshake())
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        task.cancel()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=0.1)
        store.request_disconnect.assert_not_called()
    finally:
        allow_commit.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)

    store.reserve_connection.assert_called_once()
    store.request_disconnect.assert_called_once_with(*store.reserve_connection.call_args.args)
    store.read_stream_handoff.assert_not_called()
    gateway.open.assert_not_called()
