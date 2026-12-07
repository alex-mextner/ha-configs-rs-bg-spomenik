# Copyright (C) 2026 alex-mextner
"""Exercise hold cadence, IR freshness, cancellation and transport backpressure."""

from __future__ import annotations

import asyncio
import heapq
import importlib.util
import unittest
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

SPEC = importlib.util.spec_from_file_location(
    "navigation_hold_under_test",
    Path(__file__).resolve().parents[2]
    / "custom_components/ekf_appliances/navigation_hold.py",
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
NavigationHold = MODULE.NavigationHold


class Clock:
    """Advance monotonic timers explicitly without real sleeps."""

    def __init__(self) -> None:
        self.now = 10.0
        self.handles = []
        self.serial = 0

    def schedule(self, delay, action) -> SimpleNamespace:
        handle = SimpleNamespace(cancelled=False, action=action)
        handle.cancel = lambda: setattr(handle, "cancelled", True)
        self.serial += 1
        heapq.heappush(self.handles, (self.now + delay, self.serial, handle))
        return handle

    async def advance(self, seconds) -> None:
        end = self.now + seconds
        while self.handles and self.handles[0][0] <= end:
            deadline, _, handle = heapq.heappop(self.handles)
            self.now = deadline
            if not handle.cancelled:
                handle.action()
                await asyncio.sleep(0)
        self.now = end
        await asyncio.sleep(0)


class NavigationHoldTests(unittest.IsolatedAsyncioTestCase):
    """Verify observable navigation calls across physical and asynchronous edges."""

    async def asyncSetUp(self) -> None:
        self.clock = Clock()
        self.sent = []
        self.tasks = []

        async def send(direction, target, current) -> bool:
            if current():
                self.sent.append((self.clock.now, direction, target))
                return True
            return False

        def spawn(coroutine) -> asyncio.Task:
            task = asyncio.create_task(coroutine)
            self.tasks.append(task)
            return task

        self.hold = NavigationHold(
            clock=lambda: self.clock.now,
            schedule=self.clock.schedule,
            spawn=spawn,
            send=send,
        )

    async def asyncTearDown(self) -> None:
        await self.hold.async_close()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def capture(
        self, direction="down", identity="Odroid:down:10", target=("tv", False)
    ) -> bool:
        return self.hold.capture(direction, identity, self.clock.now, target)

    async def start_hold(self) -> None:
        self.assertFalse(self.capture())
        await self.clock.advance(0.216)
        self.assertTrue(self.capture())
        await asyncio.sleep(0)

    async def test_single_press_never_generates_a_repeat(self) -> None:
        self.assertFalse(self.capture())
        await self.clock.advance(1)
        self.assertEqual(self.sent, [])
        self.assertFalse(self.hold.active)

    async def test_fast_full_frames_remain_separate_taps(self) -> None:
        for index in range(3):
            self.assertFalse(self.capture(identity=f"tap:{index}"))
            await self.clock.advance(0.080)
        await self.clock.advance(1)
        self.assertEqual(self.sent, [])

    async def test_physical_repeats_accelerate_past_input_cadence_and_cap(self) -> None:
        await self.start_hold()
        for _ in range(50):
            await self.clock.advance(0.108)
            self.assertTrue(self.capture())
        intervals = [right[0] - left[0] for left, right in pairwise(self.sent)]
        self.assertGreater(len(self.sent), 80)
        self.assertGreater(intervals[0], 0.100)
        self.assertAlmostEqual(intervals[-1], 0.050)
        self.assertTrue(all(a >= b - 1e-9 for a, b in pairwise(intervals)))
        self.assertTrue(all(value >= 0.050 - 1e-9 for value in intervals))

    async def test_missing_heartbeat_stops_inflight_and_never_restarts(self) -> None:
        await self.start_hold()
        await self.clock.advance(MODULE.HEARTBEAT_TIMEOUT)
        count = len(self.sent)
        self.assertFalse(self.hold.active)
        await self.clock.advance(10)
        self.assertEqual(len(self.sent), count)

    async def test_slow_dispatch_has_one_inflight_and_no_catchup(self) -> None:
        pending = asyncio.Event()
        entered = []

        async def slow(direction, target, current) -> bool:
            entered.append(self.clock.now)
            await pending.wait()
            if current():
                self.sent.append((self.clock.now, direction, target))
            return current()

        self.hold.send = slow
        await self.start_hold()
        for _ in range(5):
            await self.clock.advance(0.108)
            self.capture()
        self.assertEqual(len(entered), 1)
        self.hold.cancel()
        pending.set()
        await asyncio.sleep(0)
        await self.clock.advance(10)
        self.assertEqual(self.sent, [])
        self.assertEqual(len(entered), 1)

    async def test_direction_change_invalidates_old_callbacks_and_resets_ramp(
        self,
    ) -> None:
        await self.start_hold()
        old_next = self.hold._next
        self.assertFalse(self.capture("left", "Odroid:left:10.3"))
        old_next.action()
        await self.clock.advance(0.216)
        self.assertTrue(self.capture("left", "Odroid:left:10.3"))
        await asyncio.sleep(0)
        self.assertEqual([item[1] for item in self.sent], ["down", "left"])
        self.assertLess(self.clock.now - self.hold.started, 0.230)

    async def test_route_change_cancels_but_focus_refresh_does_not(self) -> None:
        await self.start_hold()
        self.hold.retain_route("tv", native=False, speaker=False)
        self.assertTrue(self.hold.active)
        self.hold.retain_route("tv", native=True, speaker=False)
        self.assertFalse(self.hold.active)
        await self.clock.advance(1)
        self.assertEqual(len(self.sent), 1)

    async def test_speaker_nonarrow_or_untrusted_source_keeps_normal_dispatch(
        self,
    ) -> None:
        for direction, identity, captured_at, target in (
            ("down", "p", 10, None),
            ("ok", "p", 10, ("tv", False)),
            ("channel_up", "p", 10, ("tv", False)),
            ("down", "p", None, ("tv", False)),
        ):
            with self.subTest(
                direction=direction, target=target, captured_at=captured_at
            ):
                self.assertFalse(
                    self.hold.capture(direction, identity, captured_at, target)
                )
                self.assertFalse(self.hold.active)
        await self.clock.advance(1)
        self.assertEqual(self.sent, [])

    async def test_stale_capture_and_silence_cannot_resume_old_speed(self) -> None:
        await self.start_hold()
        await self.clock.advance(0.240)
        self.assertTrue(
            self.hold.capture("down", "Odroid:down:10", 10.216, ("tv", False))
        )
        self.assertFalse(self.hold.active)
        self.assertFalse(self.capture())
        self.assertAlmostEqual(self.hold.started, self.clock.now)

    async def test_late_tick_recovers_on_fresh_buffered_heartbeats(self) -> None:
        await self.start_hold()
        pending_tick = self.hold._next
        captured_at = self.clock.now + 0.108
        # The loop stalls before its tick and expiry callbacks can run. A fresh
        # buffered capture arrives after the overdue tick but before expiry.
        self.clock.now += 0.250
        pending_tick.action()
        self.assertFalse(self.hold.active)
        self.assertFalse(
            self.hold.capture("down", "Odroid:down:10", captured_at, ("tv", False))
        )
        self.clock.now += 0.010
        self.assertTrue(self.capture())
        await asyncio.sleep(0)
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(self.hold.active)

    async def test_delayed_task_start_does_not_leave_active_without_worker(
        self,
    ) -> None:
        self.assertFalse(self.capture())
        self.clock.now += 0.216
        self.assertTrue(self.capture())
        self.clock.now += 0.250
        await asyncio.sleep(0)
        self.assertFalse(self.hold.active)
        self.assertEqual(self.sent, [])
        self.assertFalse(self.capture())
        self.clock.now += 0.108
        self.assertTrue(self.capture())
        await asyncio.sleep(0)
        self.assertEqual(len(self.sent), 1)

    async def test_expired_completion_allows_fresh_buffered_input_to_restart(
        self,
    ) -> None:
        release = asyncio.Event()

        async def slow(_direction, _target, _current) -> bool:
            await release.wait()
            return True

        original = self.hold.send
        self.hold.send = slow
        await self.start_hold()
        self.clock.now += 0.250
        release.set()
        await asyncio.sleep(0)
        self.assertFalse(self.hold.active)
        self.hold.send = original
        self.assertFalse(self.capture())
        self.clock.now += 0.108
        self.assertTrue(self.capture())
        await asyncio.sleep(0)
        self.assertEqual(len(self.sent), 1)

    async def test_downstream_cancellation_allows_same_press_to_recover(self) -> None:
        entered = asyncio.Event()

        async def cancelled(_direction, _target, _current) -> bool:
            entered.set()
            raise asyncio.CancelledError

        original = self.hold.send
        self.hold.send = cancelled
        await self.start_hold()
        await entered.wait()
        self.assertFalse(self.hold.active)
        self.assertIsNone(self.hold._task)
        self.hold.send = original
        self.assertFalse(self.capture())
        await self.clock.advance(0.108)
        self.assertTrue(self.capture())
        await asyncio.sleep(0)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.hold.active)

    async def test_old_completion_cannot_restart_after_new_generation(self) -> None:
        release = asyncio.Event()

        async def late(_direction, _target, _current) -> bool:
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return True

        self.hold.send = late
        await self.start_hold()
        self.hold.cancel()
        await asyncio.sleep(0)
        self.assertFalse(self.capture("left", "new"))
        release.set()
        await asyncio.sleep(0)
        await self.clock.advance(0.100)
        self.assertIsNone(self.hold._next)
        self.assertFalse(self.hold.active)


if __name__ == "__main__":
    unittest.main()
