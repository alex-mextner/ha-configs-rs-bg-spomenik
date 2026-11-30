"""Run the toilet motion actions against an isolated Home Assistant instance.

A Home Assistant runtime is required. When this file is piped to Python,
TOILET_TEST_PACKAGE supplies the base64-encoded YAML from the checkout.
"""

import asyncio
import base64
import os
import unittest
from contextlib import suppress
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml


class ToiletMotionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from homeassistant.core import Context, HomeAssistant
            from homeassistant.helpers import config_validation
            from homeassistant.helpers.script import Script
        except ImportError as exc:
            raise unittest.SkipTest("Run in the Home Assistant runtime") from exc

        encoded = os.environ.get("TOILET_TEST_PACKAGE")
        if encoded is None:
            root = Path(__file__).resolve().parents[2]
            package = root / "packages" / "toilet_1_motion_light.yaml"
            source = package.read_bytes() if package.is_file() else b""
        else:
            source = base64.b64decode(encoded, validate=True)
        if not source:
            raise AssertionError("Toilet motion lighting package is missing")

        cls.automation = next(
            automation
            for automation in yaml.safe_load(source)["automation"]
            if automation["id"] == "toilet_1_ikea_motion_light"
        )
        cls.context = Context
        cls.home_assistant = HomeAssistant
        cls.script_schema = config_validation.SCRIPT_SCHEMA
        cls.script_type = Script

    async def asyncSetUp(self):
        config_dir = self.enterContext(TemporaryDirectory())
        self.hass = self.home_assistant(config_dir)
        self.addAsyncCleanup(self.hass.async_stop)

        # Use production actions with an accelerated clock for the test suite.
        automation = deepcopy(self.automation)
        self.variables = automation["variables"]
        self.motion = self.variables["motion_entity"]
        self.light = self.variables["light_entity"]
        self.variables.update(
            fade_out_seconds=0.8,
            fade_step_seconds=0.08,
            fade_in_seconds=0.2,
            fade_in_step_seconds=0.04,
        )
        self.runner = self.script_type(
            self.hass,
            type(self).script_schema(automation["actions"]),
            automation["id"],
            "automation",
            script_mode=automation["mode"],
        )
        self.addAsyncCleanup(self.runner.async_stop)

        self.commands = []
        self.changed = asyncio.Event()
        self.hass.services.async_register("light", "turn_on", self.turn_on)
        self.hass.services.async_register("light", "turn_off", self.turn_off)

    async def turn_on(self, call):
        self.assertEqual(call.data["entity_id"], [self.light])
        brightness = call.data["brightness"]
        self.assertIsInstance(brightness, int)
        self.assertIn(brightness, range(1, 256))
        await asyncio.sleep(0.01)
        self.hass.states.async_set(
            self.light, "on", {"brightness": brightness}, context=call.context
        )
        self.commands.append(brightness)
        self.changed.set()

    async def turn_off(self, call):
        self.assertEqual(call.data["entity_id"], [self.light])
        await asyncio.sleep(0.01)
        self.hass.states.async_set(self.light, "off", context=call.context)
        self.commands.append("off")
        self.changed.set()

    async def run_trigger(self, trigger):
        await self.runner.async_run(
            {**self.variables, "trigger": {"id": trigger}}, context=self.context()
        )

    def set_light(self, brightness=None):
        state = "off" if brightness is None else "on"
        attributes = {} if brightness is None else {"brightness": brightness}
        self.hass.states.async_set(self.light, state, attributes)

    def set_motion(self, state):
        self.hass.states.async_set(self.motion, state)

    def test_fade_duration_is_twenty_minutes(self):
        self.assertEqual(self.automation["variables"]["fade_out_seconds"], 20 * 60)

    async def test_motion_fades_the_light_up_to_full_brightness(self):
        self.set_light()
        self.set_motion("on")

        await self.run_trigger("motion")

        self.assertGreater(len(self.commands), 2)
        self.assertEqual(self.commands[-1], 255)
        self.assertEqual(self.commands, sorted(self.commands))
        self.assertLess(self.commands[0], 255)

    async def test_clear_motion_dims_from_current_brightness_and_turns_off(self):
        self.set_light(150)
        self.set_motion("off")

        started = asyncio.get_running_loop().time()
        await self.run_trigger("clear")
        elapsed = asyncio.get_running_loop().time() - started

        self.assertGreaterEqual(elapsed, 0.7)
        self.assertGreater(len(self.commands), 3)
        self.assertEqual(self.commands[-1], "off")
        levels = self.commands[:-1]
        self.assertLess(levels[-1], levels[0])
        self.assertLessEqual(levels[0], 150)
        self.assertEqual(levels, sorted(levels, reverse=True))
        self.assertEqual(self.hass.states.get(self.light).state, "off")

    async def test_fresh_motion_cancels_dimming_and_prevents_late_off(self):
        self.set_light(190)
        self.set_motion("off")
        first_run = asyncio.create_task(self.run_trigger("clear"))
        await asyncio.wait_for(self.changed.wait(), timeout=0.5)
        first_dim = self.commands[-1]

        self.set_motion("on")
        await self.run_trigger("motion")
        with suppress(asyncio.CancelledError):
            await first_run
        await asyncio.sleep(0.85)

        self.assertIsInstance(first_dim, int)
        self.assertLess(first_dim, 190)
        self.assertNotIn("off", self.commands)
        self.assertEqual(self.hass.states.get(self.light).attributes["brightness"], 255)

    async def test_manual_off_during_fade_stays_off(self):
        self.set_light(190)
        self.set_motion("off")
        run = asyncio.create_task(self.run_trigger("clear"))
        await asyncio.wait_for(self.changed.wait(), timeout=0.5)
        command_count = len(self.commands)

        self.set_light()
        await run

        self.assertEqual(len(self.commands), command_count)
        self.assertEqual(self.hass.states.get(self.light).state, "off")

    async def test_reload_uses_remaining_time_from_when_motion_cleared(self):
        self.set_light(140)
        self.set_motion("off")
        await asyncio.sleep(0.45)

        started = asyncio.get_running_loop().time()
        await self.run_trigger("reload")
        elapsed = asyncio.get_running_loop().time() - started

        self.assertLess(elapsed, 0.7)
        self.assertGreater(len(self.commands), 1)
        self.assertLessEqual(self.commands[0], 140)
        self.assertEqual(self.commands[-1], "off")
        self.assertEqual(self.hass.states.get(self.light).state, "off")

    async def test_unavailable_motion_does_not_start_a_fade_on_reload(self):
        self.set_light(190)
        self.set_motion("unavailable")

        await self.run_trigger("reload")

        self.assertEqual(self.commands, [])
        self.assertEqual(self.hass.states.get(self.light).attributes["brightness"], 190)


if __name__ == "__main__":
    unittest.main()
