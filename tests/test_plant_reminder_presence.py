# Copyright (C) 2026 alex-mextner
# ruff: noqa: PLC0415 - Optional HA imports keep host-only unittest discovery usable.
"""Render the real plant-reminder presence condition with native HA zone states."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

HA_AVAILABLE = importlib.util.find_spec("homeassistant") is not None
ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(HA_AVAILABLE, "The native HA CI container supplies Home Assistant")
class PlantReminderPresenceTests(unittest.IsolatedAsyncioTestCase):
    """Zone membership uses entity IDs, independently of translated display names."""

    async def asyncSetUp(self) -> None:
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import template
        from homeassistant.util.yaml import load_yaml

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.hass = HomeAssistant(self.temp.name)
        blueprint = load_yaml(
            str(ROOT / "blueprints/automation/adaptive_plant/plant_task_reminders.yaml")
        )
        self.condition = template.Template(
            blueprint["condition"][-1]["value_template"], self.hass
        )
        self.hass.states.async_set("person.selected", "home")
        self.hass.states.async_set(
            "zone.home", "1", {"friendly_name": "Дом", "persons": ["person.selected"]}
        )

    async def asyncTearDown(self) -> None:
        await self.hass.async_stop(force=True)

    def _allowed(
        self, person: str = "person.selected", zone: str = "zone.home"
    ) -> bool:
        from homeassistant.helpers import config_validation as cv

        return cv.boolean(
            self.condition.async_render(
                {"notify_only_when_in_zone": person, "notify_zone": zone}
            )
        )

    async def test_localized_home_uses_native_membership(self) -> None:
        self.assertTrue(self._allowed())

    async def test_custom_zone_preserves_mixed_case_name(self) -> None:
        self.hass.states.async_set("person.selected", "WorkPlace")
        self.hass.states.async_set(
            "zone.office",
            "1",
            {"friendly_name": "WorkPlace", "persons": ["person.selected"]},
        )

        self.assertTrue(self._allowed(zone="zone.office"))
        self.assertFalse(
            self._allowed(person="person.someone_else", zone="zone.office")
        )

    async def test_matching_display_name_does_not_imply_membership(self) -> None:
        self.hass.states.async_set("person.selected", "workplace")
        self.hass.states.async_set(
            "zone.office", "0", {"friendly_name": "WorkPlace", "persons": []}
        )

        self.assertFalse(self._allowed(zone="zone.office"))

    async def test_empty_zone_falls_back_to_home(self) -> None:
        self.assertTrue(self._allowed(zone=""))

    async def test_unselected_person_skips_presence_filter(self) -> None:
        self.assertTrue(self._allowed(person="", zone="zone.missing"))

    async def test_missing_zone_or_membership_fails_closed(self) -> None:
        self.assertFalse(self._allowed(zone="zone.missing"))
        self.hass.states.async_set("zone.office", "unavailable")
        self.assertFalse(self._allowed(zone="zone.office"))
