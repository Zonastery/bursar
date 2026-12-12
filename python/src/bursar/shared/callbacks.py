"""Run asynchronous notifications from synchronous SDK entry points."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context


def wait_for_callback(awaitable: Awaitable[object]) -> None:
    """Await a callback, preserving its exception and the caller's context."""

    async def wait() -> None:
        await awaitable

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(wait())
        return

    # A synchronous entry point cannot nest asyncio.run on the caller's loop.
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(copy_context().run, asyncio.run, wait()).result()
