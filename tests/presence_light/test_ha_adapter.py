"""Actual HA runtime tests; the simulated bulb is the transport boundary."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

from homeassistant import loader
from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import Context, CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import frame, restore_state
from homeassistant.setup import async_setup_component
from homeassistant.util.file import WriteError

from custom_components.presence_light.light import PLATFORM_SCHEMA, async_setup_platform


class Bulb(LightEntity):
    """Simulate a dimmable actuator inside the actual HA light runtime."""

    _attr_name = "Test Toilet Bulb"
    _attr_unique_id = "test_toilet_bulb"
    _attr_supported_color_modes: ClassVar[set[ColorMode]] = {ColorMode.COLOR_TEMP}
    _attr_color_mode = ColorMode.COLOR_TEMP
    _attr_min_color_temp_kelvin = 2200
    _attr_max_color_temp_kelvin = 6500
    _attr_color_temp_kelvin = 2700
    _attr_is_on = False
    _attr_brightness = 100
    _attr_should_poll = False

    def __init__(self) -> None:
        self.calls = []
        self.gate = None
        self.started = asyncio.Event()
        self.ignore_temperature = False
        self.drop_context = False

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.calls.append(("on", kwargs))
        self.started.set()
        if self.gate is not None:
            gate, self.gate = self.gate, None
            await gate.wait()
        self._attr_is_on = True
        self._attr_brightness = kwargs.get("brightness", self._attr_brightness)
        if not self.ignore_temperature:
            self._attr_color_temp_kelvin = kwargs.get(
                "color_temp_kelvin", self._attr_color_temp_kelvin
            )
        if self.drop_context:
            self.async_set_context(Context())
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.calls.append(("off", kwargs))
        self._attr_is_on = False
        self.async_write_ha_state()


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    """Exercise facade services and lifecycle against Home Assistant."""

    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        loader.async_setup(self.hass)
        frame.async_setup(self.hass)
        self.hass.config.skip_pip = True
        self.hass.config_entries = ConfigEntries(self.hass, {})
        dr.async_setup(self.hass)
        await dr.async_load(self.hass, load_empty=True)
        await er.async_load(self.hass, load_empty=True)
        await restore_state.async_load(self.hass, load_empty=True)
        self.assertTrue(await async_setup_component(self.hass, "light", {}))
        self.component = self.hass.data["light"]
        self.bulb = Bulb()
        await self.component.async_add_entities([self.bulb])
        self.hass.states.async_set("binary_sensor.toilet_presence_occupancy", "unknown")
        self.hass.states.async_set(
            "binary_sensor.toilet_presence_radar_reports_healthy", "unknown"
        )
        self.facade = None

    async def asyncTearDown(self) -> None:
        if self.facade is not None:
            await self.facade.async_remove()
        await self.hass.async_stop(force=True)
        self.temp.cleanup()

    async def create(self, **overrides: Any) -> Any:
        config = {
            "platform": "presence_light",
            "name": "Toilet Controlled",
            "unique_id": "toilet_test",
            "enabled": True,
            "actuator": self.bulb.entity_id,
            "occupancy": "binary_sensor.toilet_presence_occupancy",
            "health": "binary_sensor.toilet_presence_radar_reports_healthy",
        }
        config.update(overrides)
        entities = []
        await async_setup_platform(self.hass, PLATFORM_SCHEMA(config), entities.extend)
        self.facade = entities[0]
        await self.component.async_add_entities(entities)
        await self.settle()
        return self.facade

    async def settle(self) -> None:
        await self.hass.async_block_till_done()
        if self.facade is not None:
            await self.facade.controller.flush()
        await self.hass.async_block_till_done()

    async def test_disabled_is_inert(self) -> None:
        facade = await self.create(enabled=False)
        self.hass.states.async_set(
            "binary_sensor.toilet_presence_radar_reports_healthy", "on"
        )
        self.hass.states.async_set("binary_sensor.toilet_presence_occupancy", "on")
        await self.settle()
        self.assertFalse(facade.available)
        self.assertEqual(self.bulb.calls, [])

    async def test_facade_already_off_repeat_persist_and_own_context(self) -> None:
        facade = await self.create()
        facade.controller._clock = lambda: (10, 1010, 720)
        await self.hass.services.async_call(
            "light", "turn_off", {"entity_id": facade.entity_id}, blocking=True
        )
        await self.settle()
        self.assertTrue((await facade.store.async_load())["suppressed"])
        first = facade.controller.policy.deadline_wall
        facade.controller._clock = lambda: (30, 1030, 720)
        await self.hass.services.async_call(
            "light", "turn_off", {"entity_id": facade.entity_id}, blocking=True
        )
        await self.settle()
        self.assertEqual(facade.controller.policy.deadline_wall, first + 20)
        self.assertEqual(facade.controller.policy.revision, 2)

    async def test_raw_off_without_user_id_even_already_off(self) -> None:
        facade = await self.create()
        await self.hass.services.async_call(
            "light", "turn_off", {"entity_id": self.bulb.entity_id}, blocking=True
        )
        await self.settle()
        self.assertTrue(facade.controller.policy.suppressed)
        self.assertEqual(facade.controller.policy.revision, 1)

    async def test_raw_brightness_steps_and_strings_keep_the_requested_level(
        self,
    ) -> None:
        self.bulb._attr_is_on = True
        self.bulb._attr_brightness = 179
        self.bulb.async_write_ha_state()
        facade = await self.create()
        for params, expected in (
            ({"brightness_step_pct": "-10"}, 153),
            ({"brightness_step": "-25"}, 128),
            ({"brightness": "100"}, 100),
            ({"brightness_pct": "50", "color_temp_kelvin": "3000"}, 128),
        ):
            with self.subTest(params=params):
                await self.hass.services.async_call(
                    "light",
                    "turn_on",
                    {"entity_id": self.bulb.entity_id, **params},
                    blocking=True,
                )
                await self.settle()
                self.assertEqual(self.bulb.brightness, expected)
                self.assertEqual(facade.controller.policy.manual_level, expected)
                self.assertFalse(facade.controller.policy.manual_pending)
        self.assertEqual(self.bulb.color_temp_kelvin, 3000)
        await self.hass.services.async_call(
            "light",
            "turn_on",
            {"entity_id": self.bulb.entity_id, "brightness_step_pct": "-100"},
            blocking=True,
        )
        await self.settle()
        self.assertFalse(self.bulb.is_on)
        self.assertTrue(facade.controller.policy.suppressed)

    async def test_raw_zero_and_negative_brightness_create_off_locks(self) -> None:
        facade = await self.create()
        for value in ("0", "-5"):
            await facade.async_turn_on(brightness=100)
            await self.settle()
            await self.hass.services.async_call(
                "light",
                "turn_on",
                {"entity_id": self.bulb.entity_id, "brightness": value},
                blocking=True,
            )
            await self.settle()
            self.assertFalse(self.bulb.is_on)
            self.assertTrue(facade.controller.policy.suppressed)

    async def test_raw_comma_separated_uppercase_target_is_normalized(self) -> None:
        facade = await self.create()
        target = f"{self.bulb.entity_id.upper()}, {self.bulb.entity_id}"
        await self.hass.services.async_call(
            "light", "turn_off", {"entity_id": target}, blocking=True
        )
        await self.settle()
        self.assertTrue(facade.controller.policy.suppressed)

    async def test_raw_toggle_on_light_creates_off_lock(self) -> None:
        self.bulb._attr_is_on = True
        self.bulb.async_write_ha_state()
        facade = await self.create()
        await self.hass.services.async_call(
            "light", "toggle", {"entity_id": self.bulb.entity_id}, blocking=True
        )
        await self.settle()
        self.assertTrue(facade.controller.policy.suppressed)
        self.assertFalse(self.bulb.is_on)

    async def test_raw_off_during_inflight_auto_on_preserves_latch(self) -> None:
        facade = await self.create()
        self.bulb.gate = gate = asyncio.Event()
        self.hass.states.async_set(
            "binary_sensor.toilet_presence_radar_reports_healthy", "on"
        )
        self.hass.states.async_set("binary_sensor.toilet_presence_occupancy", "on")
        await asyncio.wait_for(self.bulb.started.wait(), 5)
        await self.hass.services.async_call(
            "light", "turn_off", {"entity_id": self.bulb.entity_id}, blocking=True
        )
        gate.set()
        await self.settle()
        self.assertTrue(facade.controller.policy.suppressed)
        self.assertFalse(self.bulb.is_on)
        self.assertEqual(self.bulb.calls[-1][0], "off")

    async def test_unknown_health_prevents_auto_on(self) -> None:
        await self.create()
        self.hass.states.async_set("binary_sensor.toilet_presence_occupancy", "on")
        await self.settle()
        self.assertEqual(self.bulb.calls, [])

    async def test_manual_temperature_clamped_brightness_preserved(self) -> None:
        facade = await self.create()
        await facade.async_turn_on(brightness=40, color_temp_kelvin=1000)
        await self.settle()
        self.assertEqual(
            self.bulb.calls[-1], ("on", {"brightness": 40, "color_temp_kelvin": 2200})
        )
        self.assertTrue(facade.controller.policy.manual_hold)

    async def test_missing_bulb_still_records_manual_off(self) -> None:
        facade = await self.create()
        self.hass.states.async_remove(self.bulb.entity_id)
        await self.settle()
        await facade.async_turn_off()
        self.assertTrue(facade.controller.policy.suppressed)
        self.assertEqual(self.bulb.calls, [])

    async def test_duplicate_actuator_rejected(self) -> None:
        await self.create()
        config = PLATFORM_SCHEMA(
            {
                "platform": "presence_light",
                "unique_id": "second",
                "enabled": True,
                "actuator": self.bulb.entity_id,
                "occupancy": "binary_sensor.other",
                "health": "binary_sensor.other_health",
            }
        )
        with self.assertRaises(ValueError):
            await async_setup_platform(self.hass, config, lambda _: None)

    async def test_entity_rename_reopens_the_writer_and_restores_ownership(
        self,
    ) -> None:
        facade = await self.create()
        await facade.async_turn_off()
        registry = er.async_get(self.hass)
        registry.async_update_entity(
            facade.entity_id, new_entity_id="light.renamed_toilet_controller"
        )
        await self.settle()
        self.assertEqual(facade.entity_id, "light.renamed_toilet_controller")
        self.assertTrue(facade.available)
        self.assertIs(self.hass.data["presence_light"][self.bulb.entity_id], facade)
        self.assertTrue(facade.controller.policy.suppressed)
        await self.hass.services.async_call(
            "light",
            "turn_on",
            {"entity_id": facade.entity_id, "brightness": 40},
            blocking=True,
        )
        await self.settle()
        self.assertTrue(self.bulb.is_on)
        self.assertEqual(self.bulb.brightness, 40)
        await facade.async_turn_off()
        await self.settle()
        self.assertFalse(self.bulb.is_on)
        self.assertTrue((await facade.store.async_load())["suppressed"])

    async def test_corrupt_store_blocks_automatic_control_without_overwriting(
        self,
    ) -> None:
        path = Path(self.hass.config.path(".storage", "presence_light.toilet_test"))

        def corrupt_store() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"{invalid manual state")

        await self.hass.async_add_executor_job(corrupt_store)
        facade = await self.create()
        await self.occupy()
        self.assertIsNotNone(facade.extra_state_attributes["storage_error"])
        self.assertEqual(self.bulb.calls, [])
        self.assertEqual(
            await self.hass.async_add_executor_job(path.read_bytes),
            b"{invalid manual state",
        )

    async def test_actual_store_write_failure_blocks_automatic_control(self) -> None:
        facade = await self.create()
        self.now = 0
        facade.controller._clock = lambda: (self.now, 1000 + self.now, 720)
        with patch(
            "homeassistant.helpers.storage.write_utf8_file_atomic",
            side_effect=WriteError("fixture disk write failure"),
        ):
            await self.occupy()
            await facade.async_turn_off()
            await self.settle()
            self.assertIsNotNone(facade.controller.storage_error)
            self.assertFalse(self.bulb.is_on)
            self.hass.states.async_set("binary_sensor.toilet_presence_occupancy", "off")
            await self.settle()
            self.now = 15
            facade.controller.tick()
            await self.settle()
            self.now = 301
            await self.occupy()
            self.assertFalse(self.bulb.is_on)
            self.assertIsNotNone(facade.controller.storage_error)

    async def test_store_flushes_manual_state_while_ha_is_stopping(self) -> None:
        facade = await self.create()
        previous_state = self.hass.state
        try:
            self.hass.state = CoreState.stopping
            await facade.store.async_save({"suppressed": True})
            stored = json.loads(
                await self.hass.async_add_executor_job(
                    Path(facade.store.path).read_bytes
                )
            )
            self.assertTrue(stored["data"]["suppressed"])
        finally:
            self.hass.state = previous_state

    async def test_removal_reports_a_service_error_to_waiting_facade_call(self) -> None:
        facade = await self.create()
        self.bulb.gate = gate = asyncio.Event()
        request = asyncio.create_task(facade.async_turn_on(brightness=40))
        try:
            await asyncio.wait_for(self.bulb.started.wait(), 5)
            await facade.async_remove()
            self.facade = None
            with self.assertRaises(HomeAssistantError):
                await request
            self.assertFalse(request.cancelled())
        finally:
            gate.set()
            await asyncio.gather(request, return_exceptions=True)

    async def test_removal_cancels_control(self) -> None:
        facade = await self.create()
        await facade.async_remove()
        self.facade = None
        self.hass.states.async_set(
            "binary_sensor.toilet_presence_radar_reports_healthy", "on"
        )
        self.hass.states.async_set("binary_sensor.toilet_presence_occupancy", "on")
        await self.hass.async_block_till_done()
        self.assertEqual(self.bulb.calls, [])

    async def occupy(self) -> Any:
        self.hass.states.async_set(
            "binary_sensor.toilet_presence_radar_reports_healthy", "on"
        )
        self.hass.states.async_set("binary_sensor.toilet_presence_occupancy", "on")
        await self.settle()

    async def test_stale_final_off_after_confirmed_reentry_is_corrected(self) -> None:
        facade = await self.create()
        self.now = 0
        facade.controller._clock = lambda: (self.now, 1000 + self.now, 720)
        await self.occupy()
        self.hass.states.async_set("binary_sensor.toilet_presence_occupancy", "off")
        await self.settle()
        self.now = 15
        facade.controller.tick()
        await self.settle()
        self.now = 1815
        facade.controller.tick()
        await self.settle()
        self.assertFalse(self.bulb.is_on)
        self.now = 1816
        await self.occupy()
        self.assertFalse(facade.controller.policy.entry_pending)
        self.hass.states.async_set(
            "binary_sensor.toilet_presence_radar_reports_healthy", "unknown"
        )
        await self.settle()
        self.hass.states.async_set(
            "binary_sensor.toilet_presence_radar_reports_healthy", "on"
        )
        await self.settle()
        calls = len(self.bulb.calls)
        state = self.hass.states.get(self.bulb.entity_id)
        self.hass.states.async_set(self.bulb.entity_id, "off", dict(state.attributes))
        await self.settle()
        self.assertEqual(len(self.bulb.calls), calls + 1)
        self.assertEqual(self.bulb.calls[-1][0], "on")
        self.assertEqual(self.hass.states.get(self.bulb.entity_id).state, "on")
        self.assertFalse(facade.controller.policy.suppressed)

    async def test_stale_entry_level_after_confirmed_manual_setting_is_corrected(
        self,
    ) -> None:
        facade = await self.create()
        facade.controller._clock = lambda: (0, 1000, 720)
        await self.occupy()
        await facade.async_turn_on(brightness=40, color_temp_kelvin=2700)
        await self.settle()
        self.assertFalse(facade.controller.policy.manual_pending)
        calls = len(self.bulb.calls)
        state = self.hass.states.get(self.bulb.entity_id)
        stale = dict(state.attributes, brightness=179, color_temp_kelvin=4000)
        self.hass.states.async_set(self.bulb.entity_id, "on", stale)
        await self.settle()
        self.assertEqual(len(self.bulb.calls), calls + 1)
        self.assertEqual(self.bulb.calls[-1][1]["brightness"], 40)
        self.assertEqual(self.bulb.calls[-1][1]["color_temp_kelvin"], 2700)
        self.assertTrue(facade.controller.policy.manual_hold)

    async def test_night_warmest_temperature_must_be_confirmed(self) -> None:
        facade = await self.create()
        self.now = 0
        facade.controller._clock = lambda: (self.now, 1000 + self.now, 60)
        self.bulb.ignore_temperature = True
        self.bulb.drop_context = True
        await self.occupy()
        self.assertTrue(facade.controller.policy.entry_pending)
        self.assertFalse(facade.controller.policy.manual_hold)
        self.assertEqual(self.bulb.calls[-1][1]["color_temp_kelvin"], 2200)
        self.bulb.ignore_temperature = False
        self.now = 31
        facade.controller.tick()
        await self.settle()
        self.assertEqual(len(self.bulb.calls), 2)
        self.assertEqual(self.bulb.color_temp_kelvin, 2200)
        self.assertFalse(facade.controller.policy.entry_pending)

    async def test_brightness_only_bulb_exposes_temperature_limitation(self) -> None:
        self.bulb._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        self.bulb._attr_color_mode = ColorMode.BRIGHTNESS
        self.bulb.async_write_ha_state()
        facade = await self.create()
        facade.controller._clock = lambda: (0, 1000, 720)
        await self.occupy()
        self.assertFalse(facade.extra_state_attributes["color_temperature_supported"])
        self.assertNotIn("color_temp_kelvin", self.bulb.calls[-1][1])
        self.assertFalse(facade.controller.policy.entry_pending)

    async def test_removal_saves_pending_manual_off(self) -> None:
        facade = await self.create()
        facade.controller.manual_off()
        await facade.async_remove()
        self.facade = None
        saved = await facade.store.async_load()
        self.assertTrue(saved["suppressed"])
        self.assertFalse(saved["original_visit_done"])

    async def test_stale_manual_level_after_radar_recovery_is_corrected(self) -> None:
        facade = await self.create()
        facade.controller._clock = lambda: (0, 1000, 720)
        await self.occupy()
        await facade.async_turn_on(brightness=40, color_temp_kelvin=2700)
        await self.settle()
        self.hass.states.async_set(
            "binary_sensor.toilet_presence_radar_reports_healthy", "unknown"
        )
        await self.settle()
        self.hass.states.async_set(
            "binary_sensor.toilet_presence_radar_reports_healthy", "on"
        )
        await self.settle()
        calls = len(self.bulb.calls)
        state = self.hass.states.get(self.bulb.entity_id)
        stale = dict(state.attributes, brightness=179, color_temp_kelvin=4000)
        self.hass.states.async_set(self.bulb.entity_id, "on", stale)
        await self.settle()
        self.assertEqual(len(self.bulb.calls), calls + 1)
        self.assertEqual(self.bulb.calls[-1][1]["brightness"], 40)
        self.assertTrue(facade.controller.policy.manual_hold)
