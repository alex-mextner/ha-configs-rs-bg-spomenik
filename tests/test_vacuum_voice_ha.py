# Copyright (C) 2026 alex-mextner
# ruff: noqa: PLC0415 - HA is intentionally imported only in the CI boundary tests.
"""Run the real HA boundary in CI on the production Home Assistant version."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from unittest.mock import patch

HA_AVAILABLE = __import__("importlib.util").util.find_spec("homeassistant") is not None


@unittest.skipUnless(
    HA_AVAILABLE, "Home Assistant boundary is exercised by the dedicated CI job"
)
class HomeAssistantTests(unittest.IsolatedAsyncioTestCase):
    """Exercise service registration, registry catalog, and exact Dreame payloads."""

    async def asyncSetUp(self) -> None:
        from homeassistant import loader
        from homeassistant.config_entries import ConfigEntries, ConfigEntry
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import area_registry as ar
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers import floor_registry as fr
        from homeassistant.helpers import frame

        from custom_components.vacuum_voice import CONFIG_SCHEMA, async_setup

        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        loader.async_setup(self.hass)
        frame.async_setup(self.hass)
        self.hass.config.skip_pip = True
        self.hass.config_entries = ConfigEntries(self.hass, {})
        dr.async_setup(self.hass)
        await dr.async_load(self.hass, load_empty=True)
        await er.async_load(self.hass, load_empty=True)
        await ar.async_load(self.hass, load_empty=True)
        await fr.async_load(self.hass, load_empty=True)
        self.config = CONFIG_SCHEMA({"vacuum_voice": {}})
        with patch("homeassistant.helpers.discovery.async_load_platform"):
            await async_setup(self.hass, self.config)
        entry = ConfigEntry(
            data={},
            discovery_keys={},
            domain="dreame_vacuum",
            minor_version=1,
            options={},
            source="user",
            subentries_data=[],
            title="fixture",
            unique_id="fixture",
            version=1,
        )
        with patch.object(self.hass.config_entries, "async_setup", return_value=True):
            await self.hass.config_entries.async_add(entry)
        device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("dreame_vacuum", "fixture")},
            name="Борис",
        )
        registry = er.async_get(self.hass)
        self.ids = {}
        for domain, key in (
            ("vacuum", "vacuum"),
            ("camera", "map"),
            ("select", "cleaning_mode"),
            ("switch", "customized_cleaning"),
            ("sensor", "cleaning_history"),
        ):
            item = registry.async_get_or_create(
                domain,
                "dreame_vacuum",
                f"fixture_{key}",
                config_entry=entry,
                device_id=device.id,
                suggested_object_id=f"fixture_{key}",
                translation_key=key,
            )
            self.ids[key] = item.entity_id
        self.hass.states.async_set(self.ids["vacuum"], "docked", {"selected_map_id": 7})
        self.hass.states.async_set(
            self.ids["map"],
            "idle",
            {"saved_map_id": 7, "rooms": {1: {"name": "Кухня"}}},
        )
        self.hass.states.async_set(
            self.ids["cleaning_mode"],
            "sweeping",
            {"options": ["sweeping", "sweeping_and_mopping"]},
        )
        self.hass.states.async_set(self.ids["customized_cleaning"], "off")
        self.hass.states.async_set(self.ids["cleaning_history"], "unknown")
        self.calls = []

        async def mode(call) -> None:
            self.calls.append((call.domain, call.service, dict(call.data)))
            self.hass.states.async_set(
                self.ids["cleaning_mode"],
                call.data["option"],
                {"options": ["sweeping", "sweeping_and_mopping"]},
            )

        async def clean(call) -> None:
            self.calls.append((call.domain, call.service, dict(call.data)))

        self.hass.services.async_register("select", "select_option", mode)
        self.hass.services.async_register(
            "dreame_vacuum", "vacuum_clean_segment", clean
        )
        self.hass.services.async_register("dreame_vacuum", "vacuum_clean_zone", clean)
        self.hass.services.async_register("vacuum", "start", clean)
        await self.hass.async_block_till_done()

    async def asyncTearDown(self) -> None:
        self.hass.data["vacuum_voice"].close()
        await self.hass.async_stop(force=True)
        self.temp.cleanup()

    async def call(self, service: str, data: dict) -> dict:
        return await self.hass.services.async_call(
            "vacuum_voice", service, data, blocking=True, return_response=True
        )

    async def test_dry_run_and_exact_wet_payload(self) -> None:
        plan = await self.call(
            "command", {"text": "Борис помой кухню", "dry_run": True}
        )
        self.assertTrue(plan["ok"])
        self.assertEqual(self.calls, [])
        response = await self.call(
            "command", {"text": "Борис помой кухню", "dry_run": False}
        )
        self.assertTrue(response["ok"])
        self.assertEqual(self.calls[0][2]["option"], "sweeping_and_mopping")
        self.assertEqual(
            self.calls[1],
            (
                "dreame_vacuum",
                "vacuum_clean_segment",
                {"entity_id": self.ids["vacuum"], "segments": [1]},
            ),
        )

    async def test_flat_native_event_confirms_owned_start(self) -> None:
        result = await self.call("execute", {"text": "Борис убери кухню"})
        self.assertTrue(result["ok"])
        self.hass.bus.async_fire(
            "dreame_vacuum_task_status",
            {
                "entity_id": self.ids["vacuum"],
                "completed": False,
                "status": "SEGMENT_CLEANING",
                "cleaning_mode": "SWEEPING",
                "active_segments": [1],
            },
        )
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.data["vacuum_voice"].engine.status, "running")

    async def test_external_mode_edit_halts_owned_queue(self) -> None:
        await self.call("execute", {"text": "Борис убери кухню"})
        self.hass.bus.async_fire(
            "dreame_vacuum_task_status",
            {
                "entity_id": self.ids["vacuum"],
                "completed": False,
                "status": "SEGMENT_CLEANING",
                "cleaning_mode": "SWEEPING",
                "active_segments": [1],
            },
        )
        await self.hass.async_block_till_done()
        self.hass.states.async_set(
            self.ids["cleaning_mode"],
            "mopping",
            {"options": ["sweeping", "sweeping_and_mopping", "mopping"]},
        )
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.data["vacuum_voice"].engine.status, "halted")

    async def test_mode_changed_after_confirmation_never_starts(self) -> None:
        from custom_components.vacuum_voice.core import PlanError, plan_text

        backend = self.hass.data["vacuum_voice"].backend
        task = plan_text("Борис убери кухню", backend.catalog())[0]
        wait_for = asyncio.wait_for

        async def change_after_confirmation(awaitable, seconds) -> None:
            await wait_for(awaitable, seconds)
            self.hass.states.async_set(
                self.ids["cleaning_mode"],
                "mopping",
                {"options": ["sweeping", "sweeping_and_mopping", "mopping"]},
            )

        with (
            patch(
                "custom_components.vacuum_voice.backend.asyncio.wait_for",
                change_after_confirmation,
            ),
            self.assertRaises(PlanError),
        ):
            await backend.dispatch(task, lambda: True)
        self.assertEqual([call[1] for call in self.calls], ["select_option"])

    async def test_mode_override_rejects_before_any_service(self) -> None:
        self.hass.states.async_set(self.ids["customized_cleaning"], "on")
        response = await self.call("execute", {"text": "Борис помой кухню"})
        self.assertFalse(response["ok"])
        self.assertEqual(self.calls, [])

    async def test_stale_zone_map_rejects_without_mutation(self) -> None:
        response = await self.call(
            "clean",
            {
                "robot_entity_id": self.ids["vacuum"],
                "cleaning_mode": "vacuum_only",
                "target_type": "zone",
                "zone": [[0, 0, 100, 100]],
                "expected_map_id": "old",
                "dry_run": False,
            },
        )
        self.assertFalse(response["ok"])
        self.assertEqual(self.calls, [])

    async def test_rejected_backend_service_is_reported(self) -> None:
        from homeassistant.exceptions import HomeAssistantError

        async def rejected(_call) -> None:
            msg = "fixture rejection"
            raise HomeAssistantError(msg)

        self.hass.services.async_register(
            "dreame_vacuum", "vacuum_clean_segment", rejected
        )
        response = await self.call("execute", {"text": "Борис убери кухню"})
        self.assertFalse(response["ok"])
        self.assertEqual(response["code"], "service_failed")

    async def test_incomplete_dialogs_does_not_register_public_route(self) -> None:
        self.assertIsNone(self.hass.data["vacuum_voice"].dialogs)


if __name__ == "__main__":
    unittest.main()
