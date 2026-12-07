# Copyright (C) 2026 alex-mextner
"""Distinguish pending manual power changes from actual backend acknowledgements."""

from __future__ import annotations

import ast
import importlib
import unittest
from dataclasses import replace
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any

fixtures = run_path(
    str(Path(__file__).with_name("test_vacuum_voice_suction_transition.py"))
)


def load_router(core: Any) -> type:
    """Load the production service and listener decision methods."""
    source = (
        Path(__file__).parents[1] / "custom_components/vacuum_voice/__init__.py"
    ).read_text()
    definition = next(
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef) and node.name == "Router"
    )
    names = {
        "service",
        "control_intervention",
        "_pending_suction_task",
        "_pending_suction_tasks",
        "_suction_transition",
        "_is_current_control",
        "_mode_options_changed",
    }
    module = ast.parse(
        "from __future__ import annotations\nclass PowerRouter:\n    pass\n"
    )
    module.body[1].body = [
        node
        for node in definition.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in names
    ]
    catalog = importlib.import_module(core.__package__ + ".catalog")
    engine = importlib.import_module(core.__package__ + ".engine")
    namespace = {
        name: value for name, value in vars(core).items() if not name.startswith("__")
    }
    namespace.update(
        callback=lambda value: value,
        related=catalog.related,
        er=SimpleNamespace(async_get=lambda hass: hass.registry),
        rejected=engine.rejected,
    )
    with TemporaryDirectory(prefix="vacuum-power-listener-") as directory:
        path = Path(directory) / "router.py"
        path.write_text(ast.unparse(module))
        return run_path(str(path), init_globals=namespace)["PowerRouter"]


def add_second_robot(fixture: Any) -> tuple:
    """Extend the recording HA boundary with independently bound controls."""
    first = fixture.backend.catalog()[0]
    registry = fixture.backend.hass.registry.entities
    for entity, entry in tuple(registry.items()):
        second_id = entity.replace("fixture", "second")
        registry[second_id] = SimpleNamespace(
            **{
                **vars(entry),
                "entity_id": second_id,
                "device_id": "second",
                "unique_id": entry.unique_id.replace("fixture", "second"),
                "config_entry_id": "second",
            }
        )
        state = fixture.states[entity]
        fixture.states[second_id] = SimpleNamespace(
            state=state.state, attributes=dict(state.attributes)
        )
    second = replace(
        first,
        entity_id="vacuum.second",
        name="Федор",
        mode_entity_id="select.second_cleaning_mode",
        suction_entity_id="select.second_suction_level",
        history_entity_id="sensor.second_cleaning_history",
    )
    catalog = importlib.import_module(fixture.core.__package__ + ".catalog")

    def current_catalog() -> tuple:
        return tuple(
            replace(
                robot,
                suction_levels=catalog._suction(
                    fixture.states.get, robot.suction_entity_id
                )[0],
                suction_level=fixture.states[robot.suction_entity_id].state,
            )
            for robot in (first, second)
        )

    fixture.backend.catalog = current_catalog
    fixture.status.max_suction_power = False
    return first, second


class PendingPowerTests(unittest.IsolatedAsyncioTestCase):
    """Use actual Router, Engine and HABackend with recording HA services."""

    def setUp(self) -> None:
        self.fixture = fixtures["build_fixture"]()
        self.first, self.second = add_second_robot(self.fixture)
        self.router = load_router(self.fixture.core)()
        self.router.engine = self.fixture.engine
        self.router.backend = self.fixture.backend
        self.router.hass = self.fixture.backend.hass
        self.checks = []
        self.router._schedule_control_check = lambda: self.checks.append(
            self.fixture.engine.index
        )
        self.power_events = []
        self.previous = self.fixture.states[self.second.suction_entity_id]
        subscribe = self.fixture.backend._set_control.__globals__[
            "async_track_state_change_event"
        ]
        self.unsubscribe = subscribe(
            self.router.hass, [self.second.suction_entity_id], self._power_changed
        )

    def tearDown(self) -> None:
        self.unsubscribe()
        self.fixture.engine.close()

    def _power_changed(self, _event: Any) -> None:
        state = self.fixture.states[self.second.suction_entity_id]
        previous, self.previous = self.previous, state
        current = self.fixture.engine.current
        owns = getattr(self.fixture.backend, "is_applying_suction", None)
        applying = bool(
            current is not None
            and callable(owns)
            and owns(current, self.second.suction_entity_id, state.state)
        )
        self.power_events.append(
            {"old": previous.state, "new": state.state, "applying": applying}
        )
        self.router.control_intervention(self.second.suction_entity_id, state, previous)

    async def _start(self) -> str:
        task = {
            "robot_entity_id": self.first.entity_id,
            "cleaning_mode": "vacuum_only",
            "target_type": "segments",
            "segments": [1],
        }
        records = [
            task,
            {
                **task,
                "robot_entity_id": self.second.entity_id,
                "suction_level": "quiet",
            },
            {
                **task,
                "robot_entity_id": self.second.entity_id,
                "suction_level": "turbo",
            },
        ]
        response = await self.router.service(
            SimpleNamespace(
                service="start_queue",
                data={"tasks": records, "dry_run": False},
                context=None,
            )
        )
        self.assertTrue(response["ok"], response)
        self.assertEqual(len(self.fixture.engine.tasks), 3)
        return response["accepted_queue_id"]

    async def _finish_current(self) -> None:
        engine = self.fixture.engine
        task, started, index = engine.current, engine.started_at, engine.index
        await engine.task_event(
            task.robot_entity_id,
            {
                "completed": False,
                "status": "SEGMENT_CLEANING",
                "cleaning_mode": "SWEEPING",
                "active_segments": [1],
            },
        )
        await engine.task_event(task.robot_entity_id, {"completed": True})
        await engine.history_event(
            task.robot_entity_id,
            {f"run{index}": {"timestamp": started, "completed": True}},
        )

    def _cleaned_robots(self) -> list[str]:
        return [
            call["data"]["entity_id"]
            for call in self.fixture.calls
            if call["service"] == "vacuum_clean_segment"
        ]

    async def test_manual_pending_power_matching_first_choice_stops_later_override(
        self,
    ) -> None:
        await self._start()
        await self.fixture.engine.task_event(
            self.first.entity_id,
            {
                "completed": False,
                "status": "SEGMENT_CLEANING",
                "cleaning_mode": "SWEEPING",
                "active_segments": [1],
            },
        )
        await self.router.hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": self.second.suction_entity_id, "option": "quiet"},
        )
        self.assertEqual(
            self.fixture.engine.status, "halted", self.fixture.engine.snapshot()
        )
        self.assertEqual(self.fixture.engine.tasks, [])
        self.assertEqual(self._cleaned_robots(), [self.first.entity_id])
        self.assertFalse(self.power_events[-1]["applying"])

    async def test_actual_backend_quiet_then_turbo_ack_preserves_queue(self) -> None:
        queue_id = await self._start()
        await self._finish_current()
        self.assertEqual(
            self.fixture.engine.status, "starting", self.fixture.engine.snapshot()
        )
        await self._finish_current()
        self.assertEqual(
            self.fixture.engine.status, "starting", self.fixture.engine.snapshot()
        )
        self.assertEqual(self.fixture.engine.index, 2)
        self.assertEqual(self.fixture.engine.accepted_queue_id, queue_id)
        self.assertEqual(
            self._cleaned_robots(),
            [self.first.entity_id, self.second.entity_id, self.second.entity_id],
        )
        changes = [event for event in self.power_events if event["old"] != event["new"]]
        self.assertEqual([event["new"] for event in changes], ["quiet", "turbo"])

    async def test_manual_current_choice_before_power_application_is_not_an_ack(
        self,
    ) -> None:
        await self._start()
        original = self.router.hass.services.async_call

        async def before_power(
            domain: str, service: str, data: dict, **kwargs: Any
        ) -> None:
            await original(domain, service, data, **kwargs)
            if domain == "select" and data["entity_id"] == self.second.mode_entity_id:
                await original(
                    "select",
                    "select_option",
                    {"entity_id": self.second.suction_entity_id, "option": "quiet"},
                )

        self.router.hass.services.async_call = before_power
        await self._finish_current()
        self.assertEqual(
            self.fixture.engine.status, "halted", self.fixture.engine.snapshot()
        )
        self.assertEqual(self.fixture.engine.tasks, [])
        self.assertEqual(self._cleaned_robots(), [self.first.entity_id])
        self.assertFalse(self.power_events[-1]["applying"])


if __name__ == "__main__":
    unittest.main()
