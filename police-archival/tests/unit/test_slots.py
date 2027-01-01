"""Slots for departments, and stepping aside."""

from __future__ import annotations

import asyncio
import unittest

from police_archive.orchestration.slots import Place, Slots


class SlotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.order: list[str] = []

    async def enter(self, slots: Slots, name: str, done: asyncio.Event) -> None:
        async with Place(slots):
            self.order.append(name)
            await done.wait()

    async def settle(self) -> None:
        for _ in range(5):
            await asyncio.sleep(0)

    async def test_who_comes_back_goes_first(self) -> None:
        slots, done = Slots(1), asyncio.Event()
        async with Place(slots) as place:
            self.assertTrue(place.leave())
            self.assertFalse(place.leave())  # Only once.
            first = asyncio.Event()
            tasks = [asyncio.create_task(self.enter(slots, "a", first))]
            await self.settle()
            self.assertEqual(self.order, ["a"])  # Meanwhile the next one works.
            tasks += [asyncio.create_task(self.enter(slots, name, done)) for name in "bc"]
            await self.settle()
            back = asyncio.create_task(place.back())
            await self.settle()
            self.assertFalse(back.done())
            first.set()
            await back
            self.assertEqual(self.order, ["a"])
            self.assertEqual(slots.spare, 1)
            await place.back()  # It is there already.
        done.set()
        await asyncio.gather(*tasks)
        self.assertEqual(self.order, ["a", "b", "c"])
        self.assertEqual((slots._free, slots.spare), (1, 1))

    async def test_how_many_may_step_aside(self) -> None:
        slots = Slots(2)
        async with Place(slots) as one, Place(slots) as two:
            self.assertTrue(one.leave() and two.leave())
            async with Place(slots) as three:
                self.assertFalse(three.leave())
                async with Place(slots, may_leave=False) as four:
                    self.assertFalse(four.leave())
        self.assertEqual((slots._free, slots.spare), (2, 2))

    async def test_a_cancelled_wait_loses_no_slot(self) -> None:
        slots, done = Slots(1), asyncio.Event()
        await slots.take()
        waiting = [asyncio.create_task(self.enter(slots, name, done)) for name in "bcd"]
        await self.settle()
        waiting[0].cancel()  # Before its turn.
        await self.settle()
        slots.give()
        waiting[1].cancel()  # It was just given the slot.
        done.set()
        await asyncio.gather(*waiting, return_exceptions=True)
        self.assertEqual(self.order, ["d"])
        self.assertEqual(slots._free, 1)
