"""Per-host pacing shared by every worker, because all requests pass through one gateway."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    if value.strip().isdigit():
        return float(value.strip())
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


class HostThrottle:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._next_slot: dict[str, float] = {}

    async def wait(self, host: str, min_interval: float) -> float:
        """Reserve the next slot for a host, then sleep until it. Returns the delay."""
        now = self._clock()
        slot = max(now, self._next_slot.get(host, now))
        # Reserving before sleeping keeps concurrent callers from sharing one slot.
        self._next_slot[host] = slot + min_interval
        delay = slot - now
        if delay > 0:
            await self._sleep(delay)
        return delay

    def defer(self, host: str, seconds: float) -> None:
        """Push back every later request to a host, for example after Retry-After."""
        self._next_slot[host] = max(self._next_slot.get(host, 0.0), self._clock() + seconds)
