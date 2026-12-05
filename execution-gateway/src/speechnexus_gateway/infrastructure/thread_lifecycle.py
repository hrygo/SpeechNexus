"""Join a blocking resource transition before propagating async cancellation."""

import asyncio
from collections.abc import Callable

from starlette.concurrency import run_in_threadpool


async def join_thread_call[T](call: Callable[[], T]) -> tuple[T, bool]:
    pending = asyncio.create_task(run_in_threadpool(call))
    cancelled = False
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break  # Retrieve the original failure from the completed task.
    return pending.result(), cancelled
