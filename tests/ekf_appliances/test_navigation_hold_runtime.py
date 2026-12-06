# Copyright (C) 2026 alex-mextner
"""Prove hold cancellation through real HA blocking services and queued scripts."""

from __future__ import annotations

import asyncio
import tempfile
import unittest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script
from test_navigation_hold import Clock, NavigationHold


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


if __name__ == "__main__":
    unittest.main()
