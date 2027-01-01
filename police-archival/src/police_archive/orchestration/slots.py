"""Who of many departments may explore at the same time.

A website that allows one request every 15 seconds can take hours to go through its files, which
needs neither the model nor much of this computer. Such a department steps aside, and the next one
begins. If it has questions for the model after all, it is the first to get a free slot.
"""

from __future__ import annotations

import asyncio
import heapq
from itertools import count
from types import TracebackType


class Slots:
    def __init__(self, number: int) -> None:
        self._free = number
        self.spare = number  # How many more may step aside. Each still uses some memory.
        self._waiting: list[tuple[bool, int, asyncio.Future[None]]] = []
        self._order = count()

    async def take(self, returning: bool = False) -> None:
        if self._free:  # Then nobody waits: a slot that becomes free is handed over at once.
            self._free -= 1
            return
        turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiting, (not returning, next(self._order), turn))
        try:
            await turn
        except asyncio.CancelledError:
            if turn.done() and not turn.cancelled():
                self.give()
            raise

    def give(self) -> None:
        while self._waiting:
            turn = heapq.heappop(self._waiting)[2]
            if not turn.done():
                turn.set_result(None)
                return
        self._free += 1


class Place:
    """The slot of one department, for as long as it is worked on."""

    def __init__(self, slots: Slots, may_leave: bool = True) -> None:
        self._slots = slots
        self._may_leave = may_leave
        self.aside = False

    async def __aenter__(self) -> Place:
        await self._slots.take()
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        if self.aside:
            self._slots.spare += 1
        else:
            self._slots.give()

    def leave(self) -> bool:
        """Go on without a slot. False if that is not possible, now or at all."""
        if self.aside or not self._may_leave or not self._slots.spare:
            return False
        self._slots.spare -= 1
        self.aside = True
        self._slots.give()
        return True

    async def back(self) -> None:
        if self.aside:
            await self._slots.take(returning=True)
            self._slots.spare += 1
            self.aside = False
