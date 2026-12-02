# Copyright (C) 2026 alex-mextner
"""Read actual-style registries and Dreame metadata without fabricated rooms."""

from __future__ import annotations

import importlib
import unittest
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace as Item

load_modules = run_path(str(Path(__file__).with_name("test_vacuum_voice_engine.py")))[
    "load_modules"
]


class CatalogTests(unittest.TestCase):
    """Entity/device binding and map selection must stay authoritative."""

    def setUp(self) -> None:
        load_modules()
        self.module = importlib.import_module("vacuum_voice_engine_tests.catalog")
        self.entries = [
            Item(
                entity_id=f"{domain}.robot_{key}",
                domain=domain,
                platform="dreame_vacuum",
                unique_id=f"mac_{key}",
                translation_key=key,
                device_id="device",
                disabled_by=None,
                aliases=(),
                name=None,
                original_name=None,
                area_id=None,
            )
            for domain, key in (
                ("vacuum", "vacuum"),
                ("camera", "map"),
                ("select", "cleaning_mode"),
                ("switch", "customized_cleaning"),
                ("select", "cleangenius"),
                ("sensor", "cleaning_history"),
            )
        ]
        self.states = {
            "vacuum.robot_vacuum": Item(
                state="docked",
                attributes={"friendly_name": "Борис", "selected_map_id": 7},
            ),
            "camera.robot_map": Item(
                state="idle",
                attributes={
                    "saved_map_id": 7,
                    "rooms": {
                        1: {"name": "Гостиная", "x0": 0, "y0": 0, "x1": 100, "y1": 100}
                    },
                },
            ),
            "select.robot_cleaning_mode": Item(
                state="sweeping",
                attributes={"options": ["sweeping", "sweeping_and_mopping"]},
            ),
            "switch.robot_customized_cleaning": Item(state="off", attributes={}),
            "select.robot_cleangenius": Item(state="off", attributes={}),
            "sensor.robot_cleaning_history": Item(state="2026-12-01", attributes={}),
        }
        self.devices = {
            "device": Item(name_by_user="Боря", name="Dreame", area_id="room")
        }
        self.areas = {"room": Item(name="Гостиная", aliases={"Зал"}, floor_id="floor")}
        self.floors = {"floor": Item(name="Первый этаж", aliases={"Нижний этаж"})}

    def catalog(self, config: dict | None = None) -> tuple:
        return self.module.build_catalog(
            self.entries,
            self.states.get,
            self.devices,
            self.areas,
            self.floors,
            config=config or {},
        )

    def test_registry_names_floor_aliases_and_real_room_ids(self) -> None:
        robot = self.catalog()[0]
        self.assertEqual(robot.name, "Боря")
        self.assertIn("Борис", robot.aliases)
        self.assertEqual(robot.floor, "Первый этаж")
        self.assertIn("Зал", robot.rooms[0].aliases)
        self.assertEqual(robot.rooms[0].id, 1)
        self.assertTrue(robot.ready)

    def test_numeric_floor_level_supplies_russian_ordinal_alias(self) -> None:
        self.floors["floor"] = Item(name="1", level=1, aliases=set())
        robot = self.catalog()[0]
        self.assertIn("Первый этаж", robot.floor_aliases)

    def test_unavailable_or_wrong_map_is_not_ready(self) -> None:
        self.states["camera.robot_map"].attributes["saved_map_id"] = 8
        self.assertFalse(self.catalog()[0].ready)
        self.assertEqual(self.catalog()[0].rooms, ())
        self.states["camera.robot_map"].state = "unavailable"
        self.assertIsNone(self.catalog()[0].map_id)

    def test_mode_overrides_block_before_any_command(self) -> None:
        for entity_id in (
            "switch.robot_customized_cleaning",
            "select.robot_cleangenius",
        ):
            with self.subTest(entity_id=entity_id):
                self.states[entity_id].state = "on"
                self.assertFalse(self.catalog()[0].ready)
                self.states[entity_id].state = "off"

    def test_named_zones_are_pinned_to_configured_map(self) -> None:
        config = {
            "vacuum.robot_vacuum": {
                "zones": {
                    "table": {
                        "name": "Под столом",
                        "map_id": "8",
                        "zone": [[0, 0, 10, 10]],
                    }
                }
            }
        }
        self.assertEqual(self.catalog(config)[0].zones, ())
        config["vacuum.robot_vacuum"]["zones"]["table"]["map_id"] = "7"
        self.assertEqual(self.catalog(config)[0].zones[0].name, "Под столом")


if __name__ == "__main__":
    unittest.main()
