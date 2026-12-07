# Copyright (C) 2026 alex-mextner
"""Prove hold cancellation through real HA blocking services and queued scripts."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from types import SimpleNamespace

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script
from test_navigation_hold import Clock, NavigationHold
from test_universal_remote_runtime import UniversalRemoteFixture

from custom_components.ekf_appliances.receiver import ReceiverRouter


async def settled(script: Script, runs: int) -> None:
    """Allow HA cancellation callbacks to remove only the cancelled queued run."""
    for _ in range(100):
        if script.runs == runs:
            return
        await asyncio.sleep(0)
    assert script.runs == runs


class NavigationQueueTests(unittest.IsolatedAsyncioTestCase):
    """Use inert services with the same queue/cancellation boundary as remote_nav."""

    async def test_cancelled_repeat_leaves_unrelated_queued_script_runs_intact(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(
            prefix="ha-navigation-queue-test-"
        ) as config_dir:
            hass = HomeAssistant(config_dir)
            clock = Clock()
            entered, release = asyncio.Event(), asyncio.Event()
            payloads, tasks = [], []
            script = Script(
                hass,
                cv.SCRIPT_SCHEMA(
                    [{"action": "contract.record", "data": {"label": "{{ label }}"}}]
                ),
                "Navigation cancellation contract",
                "script",
                script_mode="queued",
                max_runs=5,
            )

            async def record(call) -> None:
                payloads.append(call.data["label"])
                if call.data["label"] == "first":
                    entered.set()
                    await release.wait()

            async def run(call) -> None:
                await script.async_run(dict(call.data), context=call.context)

            async def send(_direction, _target, current) -> bool:
                if not current():
                    return False
                await hass.services.async_call(
                    "script", "contract", {"label": "repeat"}, blocking=True
                )
                return True

            def spawn(coroutine) -> asyncio.Task:
                task = hass.async_create_task(coroutine, eager_start=False)
                tasks.append(task)
                return task

            hass.services.async_register("contract", "record", record)
            hass.services.async_register("script", "contract", run)
            hold = NavigationHold(
                clock=lambda: clock.now, schedule=clock.schedule, spawn=spawn, send=send
            )
            try:
                async with asyncio.timeout(5):
                    first = spawn(
                        hass.services.async_call(
                            "script", "contract", {"label": "first"}, blocking=True
                        )
                    )
                    await entered.wait()
                    self.assertFalse(
                        hold.capture("down", "physical", clock.now, ("tv", False))
                    )
                    await clock.advance(0.216)
                    self.assertTrue(
                        hold.capture("down", "physical", clock.now, ("tv", False))
                    )
                    await settled(script, 2)
                    await hold.async_close()
                    await settled(script, 1)
                    self.assertFalse(first.done())
                    release.set()
                    await first
                    await settled(script, 0)
                    await hass.services.async_call(
                        "script", "contract", {"label": "third"}, blocking=True
                    )
                    self.assertEqual(payloads, ["first", "third"])
                    self.assertEqual(script.runs, 0)
            finally:
                release.set()
                await hold.async_close()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await script.async_unload()
                await hass.async_stop()


class NavigationScriptTests(UniversalRemoteFixture):
    """Exercise the real navigation YAML, controller and HA script context."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.set_power_pair("off", "on")
        self.controller.refresh()
        self.controller.mode.select("projector")
        self.hold = self.controller.navigation_hold
        self.runtime.receiver = SimpleNamespace(
            drain_pending=lambda: None,
            enabled=True,
            source="Odroid",
            native=SimpleNamespace(connected=True),
        )

    def physical(self, direction, press_id, *, age=0.0) -> bool | None:
        return self.controller.physical_press(
            direction,
            time.time() - age,
            press_id=press_id,
            captured_monotonic=time.monotonic() - age,
        )

    async def test_nested_script_drains_cannot_dispatch_the_cancelled_direction(
        self,
    ) -> None:
        for cancel_at, replacement in ((2, "ok"), (3, "left")):
            with self.subTest(cancel_at=cancel_at, replacement=replacement):
                await self.hold.async_close()
                self.calls.clear()
                self.runtime.receiver.drain_pending = lambda: None
                self.physical("down", "old", age=0.216)
                drains = 0
                replaced = asyncio.Event()
                left_sent = asyncio.Event()

                def drain(
                    cancel_at=cancel_at, replacement=replacement, replaced=replaced
                ) -> None:
                    nonlocal drains
                    drains += 1
                    if drains != cancel_at:
                        return
                    replaced.set()
                    self.physical(replacement, "new", age=0.108)
                    if replacement == "left":
                        self.physical("left", "new")

                async def record(call, left_sent=left_sent) -> None:
                    await self.capture(call)
                    if call.data.get("method") == "Input.Left":
                        left_sent.set()

                self.runtime.receiver.drain_pending = drain
                self.hass.services.async_register("kodi", "call_method", record)
                self.assertFalse(self.physical("down", "old"))
                task = self.hold._task
                async with asyncio.timeout(3):
                    await replaced.wait()
                    await asyncio.gather(task, return_exceptions=True)
                    if replacement == "left":
                        await left_sent.wait()
                    await self.hold.async_close()
                    await settled(self.scripts["remote_nav"], 0)
                self.assertNotIn(
                    "Input.Down",
                    [
                        data.get("method")
                        for action, data in self.calls
                        if action == "kodi.call_method"
                    ],
                )

    async def test_hold_started_in_script_uses_independent_context_after_yield(
        self,
    ) -> None:
        captured = False
        methods = []

        def drain() -> None:
            nonlocal captured
            if not captured:
                captured = True
                self.physical("left", "same-press", age=0.108)
                self.physical("left", "same-press")

        async def slow_device(call) -> None:
            methods.append(call.data.get("method"))
            await asyncio.sleep(0.030)

        self.runtime.receiver.drain_pending = drain
        self.hass.services.async_register("kodi", "call_method", slow_device)
        async with asyncio.timeout(3):
            await self.hass.services.async_call(
                "script",
                "remote_nav",
                {"direction": "down", "pair": "projector", "native": False},
                blocking=True,
            )
            for _ in range(4):
                await asyncio.sleep(0.080)
                self.physical("left", "same-press")
            self.assertTrue(self.hold.active)
            self.assertGreaterEqual(methods.count("Input.Left"), 2)
            await self.hold.async_close()

    async def test_failed_repeat_and_reactivation_keep_one_rejection_identity(
        self,
    ) -> None:
        async def failed_device(_call) -> None:
            message = "inert transport unavailable"
            raise HomeAssistantError(message)

        self.hass.services.async_register("kodi", "call_method", failed_device)
        for _ in range(2):
            self.assertTrue(self.physical("down", "one-physical-press", age=0.108))
            self.assertFalse(self.physical("down", "one-physical-press"))
            task = self.hold._task
            async with asyncio.timeout(3):
                results = await asyncio.gather(task, return_exceptions=True)
                await settled(self.scripts["remote_nav"], 0)
            self.assertIsInstance(results[0], HomeAssistantError)
            self.assertFalse(self.hold.active)
        rejections = [
            data
            for action, data in self.calls
            if action == "remote_announcements.reject"
        ]
        self.assertEqual(len(rejections), 2)
        self.assertEqual(
            {data["press_id"] for data in rejections}, {"one-physical-press"}
        )
        self.assertTrue(all(data["reason"] == "command_failed" for data in rejections))

    async def test_nested_receiver_event_keeps_new_tap_independent_of_old_guard(
        self,
    ) -> None:
        router = ReceiverRouter.__new__(ReceiverRouter)
        router.runtime = self.runtime
        router.hass = self.hass
        router.source, router.enabled = "Odroid", True
        router._switching = router._closing = False
        router.callbacks = []
        router.native = SimpleNamespace(
            connected=True,
            last_error=None,
            last_press_id=None,
            last_received=None,
            last_received_monotonic=None,
            drain_pending=lambda: None,
        )
        self.runtime.receiver = router
        self.runtime.remote_controller = self.controller
        left_sent = asyncio.Event()
        methods = []
        drains = 0

        def publish(name) -> None:
            if name is not None:
                # The entity's published event launches the ordinary YAML route.
                self.background.append(
                    self.hass.async_create_task(
                        self.dispatch_captured(name, router.last_received)
                    )
                )

        def drain() -> None:
            nonlocal drains
            drains += 1
            if drains == 3:
                router.native.last_press_id = "new-left"
                router.native.last_received = time.time()
                router.native.last_received_monotonic = time.monotonic()
                router._received("Odroid", "left")

        async def record(call) -> None:
            methods.append(call.data.get("method"))
            if call.data.get("method") == "Input.Left":
                left_sent.set()

        router.add_callback(publish)
        self.hass.services.async_register("kodi", "call_method", record)
        self.physical("down", "old", age=0.216)
        router.native.drain_pending = drain
        self.physical("down", "old")
        task = self.hold._task
        async with asyncio.timeout(3):
            await left_sent.wait()
            await asyncio.gather(task, *self.background, return_exceptions=True)
            await settled(self.scripts["remote_nav"], 0)
            self.assertEqual(methods, ["Input.Left"])
            await self.hass.services.async_call(
                "script",
                "remote_nav",
                {"direction": "up", "pair": "projector", "native": False},
                blocking=True,
            )
        self.assertEqual(methods, ["Input.Left", "Input.Up"])


if __name__ == "__main__":
    unittest.main()
