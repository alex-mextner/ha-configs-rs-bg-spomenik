# Copyright (C) 2026 alex-mextner
# ruff: noqa: PLC0415 - Optional HA imports keep host-only unittest discovery usable.
"""Exercise the deployed studio script against isolated Home Assistant services."""

from __future__ import annotations

import asyncio
import importlib.util
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

HA_AVAILABLE = importlib.util.find_spec("homeassistant") is not None
ROOT = Path(__file__).resolve().parents[1]
RELAY = "light.studio_sw"
BULB = "light.studiia"


@unittest.skipUnless(HA_AVAILABLE, "The native HA CI container supplies Home Assistant")
class StudioLightStartupTests(unittest.IsolatedAsyncioTestCase):
    """Run the actual YAML with stale cloud acknowledgements and a booting bulb."""

    async def asyncSetUp(self) -> None:
        from homeassistant.core import Context, HomeAssistant
        from homeassistant.helpers import config_validation as cv
        from homeassistant.helpers import frame, template
        from homeassistant.helpers.script import Script
        from homeassistant.util.yaml import load_yaml

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        custom_templates = Path(self.temp.name) / "custom_templates"
        custom_templates.mkdir()
        (custom_templates / "light_defaults.jinja").write_text(
            (ROOT / "custom_templates/light_defaults.jinja").read_text(
                encoding="utf-8"
            ),
            encoding="utf-8",
        )
        self.hass = HomeAssistant(self.temp.name)
        self.context = Context()
        frame.async_setup(self.hass)
        await template.async_load_custom_templates(self.hass)
        config = load_yaml(str(ROOT / "packages/studio_light.yaml"))["script"][
            "studio_light_set"
        ]
        self.script = Script(
            self.hass,
            cv.SCRIPT_SCHEMA(config["sequence"]),
            "studio_light_set",
            "script",
            script_mode=config["mode"],
        )
        self.commands: list[tuple[float, dict[str, object]]] = []
        self.hardware: dict[str, object] = {}
        self.ack_after_attempt = 1
        self.updates = 0
        self.relay_on = asyncio.Event()
        self.hass.states.async_set(RELAY, "off")
        # The cloud keeps reporting on while the physical bulb has no power.
        self.hass.states.async_set(BULB, "on", {"brightness": 200, "effect": "Old"})
        self.hass.services.async_register("light", "turn_on", self._turn_on)
        self.hass.services.async_register(
            "homeassistant", "update_entity", self._update_entity
        )

    async def asyncTearDown(self) -> None:
        await self.script.async_stop()
        await self.hass.async_stop(force=True)

    def _relay_age(self) -> float:
        return (
            datetime.now(UTC) - self.hass.states.get(RELAY).last_changed
        ).total_seconds()

    def _set_relay_age(self, seconds: float) -> None:
        self.hass.states.async_set(RELAY, "on")
        # Give this isolated State the timestamp of an earlier physical transition.
        self.hass.states.get(RELAY).last_changed = datetime.now(UTC) - timedelta(
            seconds=seconds
        )

    async def _turn_on(self, call) -> None:
        entities = call.data["entity_id"]
        entity = entities[0] if isinstance(entities, list) else entities
        if entity == RELAY:
            self.hass.states.async_set(RELAY, "on")
            self.relay_on.set()
        else:
            self.assertEqual(entity, BULB)
            values = {
                key: value for key, value in call.data.items() if key != "entity_id"
            }
            age = self._relay_age()
            self.commands.append((age, values))
            # Commands before boot are silently lost, even when the cloud says OK.
            if age >= 5:
                self.hardware.update(values)
            if len(self.commands) >= self.ack_after_attempt:
                attributes = dict(self.hass.states.get(BULB).attributes)
                attributes.update(values)
                self.hass.states.async_set(BULB, "on", attributes)
        await asyncio.sleep(0)

    async def _update_entity(self, call) -> None:
        self.updates += 1
        await asyncio.sleep(0)

    async def test_restart_during_boot_preserves_latest_brightness(self) -> None:
        initial = asyncio.create_task(self.script.async_run({}, context=self.context))
        await asyncio.wait_for(self.relay_on.wait(), timeout=2)
        await asyncio.sleep(0.05)
        self.assertTrue(self.script.is_running)

        await asyncio.wait_for(
            self.script.async_run({"brightness": 73}, context=self.context), timeout=12
        )
        with self.assertRaises(asyncio.CancelledError):
            await initial

        self.assertEqual(self.hardware.get("brightness"), 73)
        self.assertTrue(self.commands)
        self.assertTrue(all(values["brightness"] == 73 for _, values in self.commands))
        self.assertGreaterEqual(min(age for age, _ in self.commands), 5)

    async def test_stale_cloud_ack_does_not_finish_before_bulb_boots(self) -> None:
        await asyncio.wait_for(
            self.script.async_run({"brightness": 73}, context=self.context), timeout=12
        )

        self.assertEqual(self.hardware.get("brightness"), 73)
        self.assertGreaterEqual(min(age for age, _ in self.commands), 5)
        self.assertGreaterEqual(self.updates, 1)

    async def test_recent_power_on_retries_until_cloud_confirms(self) -> None:
        self._set_relay_age(6)
        self.ack_after_attempt = 3

        await asyncio.wait_for(
            self.script.async_run({"brightness": 73}, context=self.context), timeout=8
        )

        self.assertEqual(len(self.commands), 3)
        self.assertEqual(self.hardware.get("brightness"), 73)
        self.assertEqual(self.hass.states.get(BULB).attributes["brightness"], 73)

    async def test_established_power_uses_one_request_without_default_scene(
        self,
    ) -> None:
        self._set_relay_age(60)

        await asyncio.wait_for(
            self.script.async_run({"brightness": 73}, context=self.context), timeout=2
        )

        self.assertEqual(len(self.commands), 1)
        self.assertEqual(self.commands[0][1], {"brightness": 73})
        self.assertEqual(self.updates, 0)

    async def test_recent_successful_start_preserves_color_on_dimming(self) -> None:
        self._set_relay_age(6)
        self.hass.states.async_set(BULB, "on", {"brightness": 200, "effect": "Chosen"})

        await asyncio.wait_for(
            self.script.async_run({"brightness": 73}, context=self.context), timeout=4
        )

        self.assertEqual(self.commands[0][1], {"brightness": 73})
        self.assertEqual(self.hass.states.get(BULB).attributes["effect"], "Chosen")
