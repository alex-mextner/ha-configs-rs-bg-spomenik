# Copyright (C) 2026 alex-mextner
"""Exercise native suction availability at the real HA service boundary."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from runpy import run_path

_fixtures = run_path(str(Path(__file__).with_name("test_vacuum_voice_ha.py")))


@unittest.skipUnless(
    _fixtures["HA_AVAILABLE"], "The native CI job supplies Home Assistant"
)
class SuctionAvailabilityHaTests(unittest.IsolatedAsyncioTestCase):
    """Reuse the existing HA fixture without inheriting its complete test suite."""

    asyncSetUp = _fixtures["HomeAssistantTests"].asyncSetUp
    asyncTearDown = _fixtures["HomeAssistantTests"].asyncTearDown
    _initial_states = _fixtures["HomeAssistantTests"]._initial_states
    _native_busy_event = _fixtures["HomeAssistantTests"]._native_busy_event
    call = _fixtures["HomeAssistantTests"].call

    async def test_native_suction_availability_during_dry_mode_preserves_queue(
        self,
    ) -> None:
        # Dreame max power hides suction in dry mode, without a manual power edit.
        mode = self.ids["cleaning_mode"]
        self.hass.states.async_set(
            mode, "sweeping_and_mopping", dict(self.hass.states.get(mode).attributes)
        )
        self.hass.states.async_set(
            self.ids["cleaning_history"], "2026-12-03T00:00:00+00:00", {}
        )
        await self.hass.async_block_till_done()

        async def native_mode(call) -> None:
            self.calls.append((call.domain, call.service, dict(call.data)))
            entity = call.data["entity_id"]
            self.hass.states.async_set(
                entity,
                call.data["option"],
                dict(self.hass.states.get(entity).attributes),
            )
            if entity == mode:
                power = self.ids["suction_level"]
                self.hass.states.async_set(
                    power,
                    "unavailable" if call.data["option"] == "sweeping" else "standard",
                    dict(self.hass.states.get(power).attributes),
                )
            await asyncio.sleep(0)

        self.hass.services.async_register("select", "select_option", native_mode)
        task = {
            "robot_entity_id": self.ids["vacuum"],
            "cleaning_mode": "vacuum_only",
            "target_type": "segments",
            "segments": [1],
        }
        response = await self.call(
            "start_queue",
            {
                "tasks": [
                    task,
                    {
                        **task,
                        "cleaning_mode": "vacuum_and_mop",
                        "suction_level": "quiet",
                    },
                ],
                "dry_run": False,
            },
        )
        await self.hass.async_block_till_done()
        router = self.hass.data["vacuum_voice"]
        self.assertTrue(response["ok"], response)
        self.assertEqual(router.engine.status, "starting")
        self.assertEqual(len(router.engine.tasks), 2)
        self.assertEqual(
            [call[1] for call in self.calls], ["select_option", "vacuum_clean_segment"]
        )
        self.assertEqual(
            self.hass.states.get(self.ids["suction_level"]).state, "unavailable"
        )

    async def test_required_current_power_loss_still_stops_queue(self) -> None:
        response = await self.call(
            "clean",
            {
                "robot_entity_id": self.ids["vacuum"],
                "cleaning_mode": "vacuum_only",
                "target_type": "segments",
                "segments": [1],
                "suction_level": "quiet",
                "dry_run": False,
            },
        )
        self.assertTrue(response["ok"], response)
        await self._native_busy_event(
            {
                "completed": False,
                "status": "SEGMENT_CLEANING",
                "active_segments": [1],
                "cleaning_mode": "SWEEPING",
            }
        )
        router = self.hass.data["vacuum_voice"]
        self.assertEqual(router.engine.status, "running")
        dispatched = list(self.calls)
        power = self.ids["suction_level"]
        self.hass.states.async_set(
            power, "unavailable", dict(self.hass.states.get(power).attributes)
        )
        await self.hass.async_block_till_done()
        self.assertEqual(router.engine.status, "halted")
        self.assertEqual(router.engine.tasks, [])
        self.assertEqual(self.calls, dispatched)
