"""Bounded retries for gateway calls."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from police_archive.config import Limits
from police_archive.fetch.client import FetchError

Sleep = Callable[[float], Awaitable[None]]


async def with_retries[T](
    operation: Callable[[], Awaitable[T]], limits: Limits, sleep: Sleep = asyncio.sleep
) -> T:
    attempt = 0
    while True:
        try:
            return await operation()
        except FetchError as exc:
            delay = exc.retry_after if exc.retry_after is not None else float(2**attempt)
            # A server that asks for a longer pause than allowed is not contacted again.
            if (
                not exc.retryable
                or attempt >= limits.max_retries
                or delay > limits.max_retry_after_seconds
            ):
                raise
            attempt += 1
            await sleep(delay)
