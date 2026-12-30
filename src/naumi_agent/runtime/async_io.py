"""Cancellation boundaries for work that cannot be interrupted safely."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any


async def finish_on_cancel[T](operation: Coroutine[Any, Any, T]) -> T:
    """Drain even after repeated cancellation, then propagate the original cancellation."""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()  # Retrieve a late worker error without masking cancellation.
        raise
