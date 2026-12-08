# Copyright 2026 Alex Mextner
"""Lifecycle regressions for Kolyan's status observer; no device calls."""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import json
import math
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import jinja2
import yaml

if TYPE_CHECKING:
    from collections.abc import Iterator

NOW = 1_796_670_000


class States:
    """Minimal state registry for the real package templates."""

    def __init__(self) -> None:
        self.values = {}

    def set(self, entity, value, age=0, **attributes: Any) -> None:
        self.values[entity] = SimpleNamespace(
            state=str(value),
            last_changed=dt.datetime.fromtimestamp(NOW - age, dt.UTC),
            attributes=attributes,
        )

    def __call__(self, entity) -> str:
        item = self[entity]
        return item.state if item else "unknown"

    def __getitem__(self, entity) -> SimpleNamespace | None:
        """Return an HA-like state object or None."""
        return self.values.get(entity)


def from_json(value, default=None) -> Any:
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def is_number(value) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


class Runner:
    """Render the real package templates and execute only their declarative branches."""

    def __init__(self, states) -> None:
        self.states = states
        self.now = NOW
        self.calls = []
        self.notify_failures = 0
        self.env = jinja2.Environment(
            undefined=jinja2.StrictUndefined,
            autoescape=False,  # noqa: S701 - HA native templates, not HTML
        )
        self.env.filters["sha256"] = lambda value: hashlib.sha256(
            value.encode()
        ).hexdigest()
        self.env.filters["from_json"] = from_json
        self.env.filters["to_json"] = lambda value: json.dumps(
            value, ensure_ascii=False
        )
        self.env.globals.update(
            states=states,
            is_state=lambda entity, value: states(entity) == value,
            has_value=lambda entity: states(entity) not in ("unknown", "unavailable"),
            state_attr=lambda entity, key: (
                states[entity].attributes.get(key) if states[entity] else None
            ),
            now=lambda: dt.datetime.fromtimestamp(self.now, dt.UTC),
            as_timestamp=lambda value, _default=None: (
                value.timestamp() if isinstance(value, dt.datetime) else float(value)
            ),
            is_number=is_number,
        )

    def render(self, value, variables) -> Any:
        if isinstance(value, dict):
            return {k: self.render(v, variables) for k, v in value.items()}
        if isinstance(value, list):
            return [self.render(v, variables) for v in value]
        if not isinstance(value, str) or not any(s in value for s in ("{{", "{%")):
            return value
        rendered = self.env.from_string(value).render(**variables).strip()
        try:
            return ast.literal_eval(rendered)
        except (ValueError, SyntaxError):
            return rendered

    def run(self, sequence, variables=None) -> None:
        variables = dict(variables or {})
        for step in sequence:
            if not self.run_step(step, variables):
                return

    def run_step(self, step, variables) -> bool:
        if "variables" in step:
            for key, value in step["variables"].items():
                variables[key] = self.render(value, variables)
        elif "condition" in step:
            return bool(self.render(step["value_template"], variables))
        elif "choose" in step:
            self.choose(step["choose"], variables)
        else:
            self.call(step, variables)
        return True

    def choose(self, choices, variables) -> None:
        for choice in choices:
            if self.render(choice["conditions"], variables):
                self.run(choice["sequence"], variables)
                return

    def call(self, step, variables) -> None:
        action = step["action"]
        data = self.render(step.get("data", {}), variables)
        self.calls.append((action, data))
        if action.startswith("notify.") and self.notify_failures:
            self.notify_failures -= 1
            message = "Synthetic notification transport failure"
            raise RuntimeError(message)
        if action == "input_text.set_value":
            entity = self.render(step["target"]["entity_id"], variables)
            self.states.set(entity, data["value"])
        elif action == "input_datetime.set_datetime":
            entity = self.render(step["target"]["entity_id"], variables)
            self.states.set(entity, data["timestamp"])

    @property
    def notifications(self) -> list[dict[str, Any]]:
        return [data for action, data in self.calls if action.startswith("notify.")]


def actions(value) -> Iterator[str]:
    if isinstance(value, dict):
        if "action" in value:
            yield value["action"]
        for child in value.values():
            yield from actions(child)
    elif isinstance(value, list):
        for child in value:
            yield from actions(child)


PACKAGE = yaml.safe_load(
    (
        Path(__file__).resolve().parents[1] / "packages/kolyan_live_activity.yaml"
    ).read_text()
)
SEQUENCE = PACKAGE["script"]["kolyan_publish_live_activity"]["sequence"]


class KolyanLiveActivityTests(unittest.TestCase):
    """Exercise real cleaning transitions through the YAML observer."""

    def setUp(self) -> None:
        self.states = States()
        self.runner = Runner(self.states)
        self.states.set("vacuum.kolian", "cleaning", vacuum_state="sweeping")
        self.states.set("sensor.kolian_task_status", "cleaning")
        self.states.set("sensor.kolian_cleaned_area", "12")
        self.states.set("sensor.kolian_cleaning_time", "8")
        self.states.set("sensor.kolian_current_room", "Living room", room_id=5)

    def publish(self) -> list[dict[str, Any]]:
        self.runner.run(SEQUENCE)
        return self.runner.notifications

    def test_current_idle_route_error_does_not_start(self) -> None:
        self.states.set("vacuum.kolian", "error")
        self.states.set("sensor.kolian_task_status", "completed")
        self.assertFalse(self.publish())

    def test_cleaning_has_room_area_time_without_fake_percentage(self) -> None:
        message = self.publish()[0]
        self.assertEqual(message["title"], "Колян")
        self.assertIn("Гостиная", message["message"])
        self.assertIn("12 м²", message["message"])
        self.assertEqual(message["data"]["critical_text"], "8 мин")
        self.assertEqual(message["data"]["tag"], "home-kolyan")
        self.assertNotIn("progress", message["data"])

    def test_pause_resume_return_and_dock(self) -> None:
        self.publish()
        for state, label in [
            ("paused", "Пауза"),
            ("cleaning", "8 мин"),
            ("returning", "Домой"),
        ]:
            self.states.set(
                "vacuum.kolian",
                state,
                vacuum_state="sweeping" if state == "cleaning" else state,
            )
            self.assertEqual(self.publish()[-1]["data"]["critical_text"], label)
        self.states.set("vacuum.kolian", "docked")
        self.states.set("sensor.kolian_task_status", "completed")
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")

    def test_only_an_existing_job_can_show_an_error(self) -> None:
        self.states.set("vacuum.kolian", "error")
        self.assertFalse(self.publish())
        self.states.set("vacuum.kolian", "cleaning", vacuum_state="sweeping")
        self.publish()
        self.states.set("vacuum.kolian", "error")
        self.assertEqual(self.publish()[-1]["data"]["critical_text"], "Ошибка")
        self.states.set("sensor.kolian_task_status", "completed")
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")

    def test_active_error_at_base_is_not_hidden_by_dock_status(self) -> None:
        self.publish()
        self.states.set("vacuum.kolian", "error", vacuum_state="washing", docked=True)
        self.states.set("sensor.kolian_task_status", "auto_cleaning_washing_paused")
        before = len(self.runner.notifications)
        message = self.publish()[-1]
        self.assertEqual(len(self.runner.notifications), before + 1)
        self.assertEqual(message["data"]["critical_text"], "Ошибка")
        self.assertEqual(message["data"]["notification_icon_color"], "#EF5350")
        self.states.set("sensor.kolian_task_status", "completed")
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")

    def test_dedup_room_area_bucket_and_heartbeat(self) -> None:
        self.publish()
        self.publish()
        self.assertEqual(len(self.runner.notifications), 1)
        self.states.set("sensor.kolian_cleaned_area", "14")
        self.publish()
        self.assertEqual(len(self.runner.notifications), 1)
        self.states.set("sensor.kolian_current_room", "Hall", room_id=3)
        self.publish()
        self.assertEqual(len(self.runner.notifications), 2)
        self.runner.now += 300
        self.publish()
        self.assertEqual(len(self.runner.notifications), 3)

    def test_offline_grace_then_clear_and_restore(self) -> None:
        self.publish()
        self.states.set("vacuum.kolian", "unavailable", age=10)
        self.assertEqual(self.publish()[-1]["data"]["critical_text"], "Офлайн")
        self.runner.now += 300
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")
        self.states.set("vacuum.kolian", "cleaning", vacuum_state="sweeping")
        self.assertTrue(self.publish()[-1]["data"]["live_update"])

    def test_restart_restores_helper_and_terminal_clear_is_not_repeated(self) -> None:
        self.publish()
        self.runner = Runner(self.states)
        self.assertFalse(self.publish())
        self.states.set("vacuum.kolian", "idle")
        self.states.set("sensor.kolian_task_status", "completed")
        self.publish()
        self.publish()
        self.assertEqual(len(self.runner.notifications), 1)

    def test_fractional_source_timestamp_clears_at_exact_five_minutes(self) -> None:
        self.publish()
        self.runner.now = NOW + 0.75
        self.states.set("vacuum.kolian", "unavailable", age=-0.75)
        self.publish()
        self.runner.now += 300
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")

    def test_off_grid_send_refreshes_at_the_next_heartbeat_boundary(self) -> None:
        self.runner.now = NOW + 10
        self.publish()
        self.runner.now = NOW + 300
        self.publish()
        self.assertEqual(len(self.runner.notifications), 2)
        self.publish()
        self.assertEqual(len(self.runner.notifications), 2)

    def test_outage_transition_and_restart_keep_the_original_deadline(self) -> None:
        self.publish()
        self.runner.now = NOW + 0.75
        self.states.set("vacuum.kolian", "unavailable")
        self.publish()
        first = json.loads(self.states("input_text.kolyan_live_activity_state"))[
            "offline_since"
        ]
        scheduled = float(self.states("input_datetime.kolyan_live_activity_deadline"))
        self.assertEqual(scheduled, NOW + 301)
        self.runner.now = NOW + 240.75
        self.states.set("vacuum.kolian", "unknown")
        self.publish()
        self.assertEqual(
            json.loads(self.states("input_text.kolyan_live_activity_state"))[
                "offline_since"
            ],
            first,
        )
        self.assertEqual(
            float(self.states("input_datetime.kolyan_live_activity_deadline")),
            scheduled,
        )
        self.runner = Runner(self.states)
        self.runner.now = scheduled
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")

    def test_clear_retries_are_bounded_even_when_a_service_raises(self) -> None:
        self.publish()
        self.states.set("vacuum.kolian", "idle")
        self.states.set("sensor.kolian_task_status", "completed")
        self.runner.notify_failures = 1
        with self.assertRaises(RuntimeError):
            self.publish()
        pending = json.loads(self.states("input_text.kolyan_live_activity_state"))
        self.assertTrue(pending["pending_clear"])
        self.assertEqual(pending["clear_attempts"], 1)
        self.publish()
        self.assertEqual(len(self.runner.notifications), 2)
        for attempt in [2, 3]:
            self.runner.now += 60
            self.publish()
            self.assertEqual(
                json.loads(self.states("input_text.kolyan_live_activity_state"))[
                    "clear_attempts"
                ],
                attempt,
            )
        exhausted = json.loads(self.states("input_text.kolyan_live_activity_state"))
        self.assertFalse(exhausted["pending_clear"])
        self.assertTrue(exhausted["clear_exhausted"])
        self.runner.now += 3600
        self.publish()
        clears = [
            m for m in self.runner.notifications if m["message"] == "clear_notification"
        ]
        self.assertEqual(len(clears), 3)

    def test_an_old_clear_deadline_cannot_clear_a_new_active_job(self) -> None:
        self.publish()
        self.states.set("vacuum.kolian", "idle")
        self.states.set("sensor.kolian_task_status", "completed")
        self.publish()
        self.states.set("vacuum.kolian", "cleaning", vacuum_state="sweeping")
        self.publish()
        self.runner.now += 60
        self.publish()
        clears = [
            m for m in self.runner.notifications if m["message"] == "clear_notification"
        ]
        self.assertEqual(len(clears), 1)
        self.assertTrue(
            json.loads(self.states("input_text.kolyan_live_activity_state"))["active"]
        )

    def test_static_paused_state_is_not_republished_by_heartbeats(self) -> None:
        self.publish()
        self.states.set("vacuum.kolian", "paused")
        self.publish()
        before = len(self.runner.notifications)
        self.runner.now += 3600
        self.publish()
        self.assertEqual(len(self.runner.notifications), before)

    def test_deadline_trigger_is_persistent_and_reload_reconciles(self) -> None:
        triggers = PACKAGE["automation"][0]["triggers"]
        deadlines = []
        for trigger in triggers:
            if trigger["trigger"] == "time":
                value = trigger["at"]
                deadlines.extend(value if isinstance(value, list) else [value])
        self.assertIn("input_datetime.kolyan_live_activity_deadline", deadlines)
        self.assertTrue(
            any(t.get("event_type") == "automation_reloaded" for t in triggers)
        )
        for helper in PACKAGE["input_datetime"].values():
            self.assertTrue(helper["has_date"])
            self.assertTrue(helper["has_time"])
            self.assertNotIn("initial", helper)

    def test_known_ongoing_task_stays_visible_while_washing_at_the_dock(self) -> None:
        self.publish()
        self.states.set("vacuum.kolian", "docked")
        self.states.set("sensor.kolian_task_status", "auto_cleaning_washing_paused")
        self.assertEqual(self.publish()[-1]["data"]["critical_text"], "На базе")  # noqa: RUF001 - Russian status label
        self.states.set("sensor.kolian_task_status", "completed")
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")

    def test_docking_paused_and_idle_task_do_not_start_an_activity(self) -> None:
        self.states.set("vacuum.kolian", "docked")
        for task in ["cleaning", "docking_paused", "completed", "fast_mapping"]:
            self.states.set("sensor.kolian_task_status", task)
            self.assertFalse(self.publish())

    def test_failed_offline_push_does_not_age_the_next_outage(self) -> None:
        self.publish()
        self.runner.now = NOW + 10
        self.states.set("vacuum.kolian", "unavailable")
        self.runner.notify_failures = 1
        with self.assertRaises(RuntimeError):
            self.publish()
        self.runner.now = NOW + 20
        self.states.set("vacuum.kolian", "cleaning", vacuum_state="sweeping")
        self.publish()
        recovered = json.loads(self.states("input_text.kolyan_live_activity_state"))
        self.assertNotIn("offline_since", recovered)
        self.runner.now = NOW + 290
        self.states.set("vacuum.kolian", "unavailable")
        self.publish()
        self.assertEqual(
            json.loads(self.states("input_text.kolyan_live_activity_state"))[
                "offline_since"
            ],
            NOW + 290,
        )
        self.runner.now = NOW + 310
        self.publish()
        self.assertFalse(
            any(m["message"] == "clear_notification" for m in self.runner.notifications)
        )
        self.runner.now = NOW + 590
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")

    def test_expired_saved_outage_ends_online_continuations_after_restart(self) -> None:
        for state in ["paused", "returning", "error", "docked"]:
            with self.subTest(state=state):
                self.setUp()
                self.publish()
                self.runner.now = NOW + 10
                self.states.set("vacuum.kolian", "unavailable")
                self.publish()
                self.states.set(
                    "vacuum.kolian", state, vacuum_state="washing", docked=True
                )
                self.runner = Runner(self.states)
                self.runner.now = NOW + 400
                self.assertEqual(self.publish()[-1]["message"], "clear_notification")
                saved = json.loads(self.states("input_text.kolyan_live_activity_state"))
                self.assertFalse(saved["active"])

    def test_actual_cleaning_can_resume_after_an_expired_saved_outage(self) -> None:
        self.publish()
        self.runner.now = NOW + 10
        self.states.set("vacuum.kolian", "unavailable")
        self.publish()
        self.states.set("vacuum.kolian", "cleaning", vacuum_state="sweeping")
        self.runner = Runner(self.states)
        self.runner.now = NOW + 400
        self.assertTrue(self.publish()[-1]["data"]["live_update"])
        saved = json.loads(self.states("input_text.kolyan_live_activity_state"))
        self.assertTrue(saved["active"])
        self.assertNotIn("offline_since", saved)

    def test_standalone_dock_maintenance_does_not_start_cleaning(self) -> None:
        for operation in [
            "washing",
            "station_cleaning",
            "draining",
            "auto_water_draining",
        ]:
            with self.subTest(operation=operation):
                self.setUp()
                self.states.set(
                    "vacuum.kolian",
                    "cleaning",
                    vacuum_state=operation,
                    docked=True,
                )
                self.states.set("sensor.kolian_task_status", "completed")
                self.assertFalse(self.publish())

    def test_native_washing_keeps_only_an_existing_cleaning_job_at_the_base(
        self,
    ) -> None:
        self.publish()
        self.states.set(
            "vacuum.kolian",
            "cleaning",
            vacuum_state="washing",
            docked=True,
        )
        self.states.set("sensor.kolian_task_status", "auto_cleaning_washing_paused")
        self.assertEqual(self.publish()[-1]["data"]["critical_text"], "На базе")  # noqa: RUF001 - Russian status label
        self.states.set("sensor.kolian_task_status", "completed")
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")

    def test_native_operation_changes_are_observed_without_ha_state_changes(
        self,
    ) -> None:
        self.assertTrue(
            any(
                trigger.get("trigger") == "state"
                and trigger.get("entity_id") == "vacuum.kolian"
                and trigger.get("attribute") == "vacuum_state"
                for trigger in PACKAGE["automation"][0]["triggers"]
            )
        )

    def test_retained_dock_attributes_cannot_mask_offline_or_its_deadline(self) -> None:
        for state in ["unavailable", "unknown"]:
            for task in ["cleaning", "auto_cleaning_washing_paused"]:
                with self.subTest(state=state, task=task):
                    self.runner = Runner(self.states)
                    self.states.set("input_text.kolyan_live_activity_state", "{}")
                    self.states.set(
                        "vacuum.kolian", "cleaning", vacuum_state="sweeping"
                    )
                    self.states.set("sensor.kolian_task_status", "cleaning")
                    self.publish()
                    self.runner.now = NOW + 0.75
                    self.states.set(
                        "vacuum.kolian", state, vacuum_state="washing", docked=True
                    )
                    self.states.set("sensor.kolian_task_status", task)
                    before = len(self.runner.notifications)
                    message = self.publish()[-1]
                    self.assertEqual(len(self.runner.notifications), before + 1)
                    self.assertEqual(message["data"]["critical_text"], "Офлайн")
                    saved = json.loads(
                        self.states("input_text.kolyan_live_activity_state")
                    )
                    self.assertEqual(saved["offline_since"], NOW + 0.75)
                    deadline = float(
                        self.states("input_datetime.kolyan_live_activity_deadline")
                    )
                    self.assertEqual(deadline, NOW + 301)
                    self.runner.now = deadline
                    self.assertEqual(
                        self.publish()[-1]["message"], "clear_notification"
                    )
                    self.assertFalse(
                        json.loads(
                            self.states("input_text.kolyan_live_activity_state")
                        )["active"]
                    )

    def test_only_notify_and_helper_actions_no_vacuum_start(self) -> None:
        self.assertEqual(
            set(actions(PACKAGE)),
            {
                "notify.mobile_app_echowhiskey536",
                "input_text.set_value",
                "input_datetime.set_datetime",
                "script.kolyan_publish_live_activity",
            },
        )
        self.assertNotIn("initial", PACKAGE["input_text"]["kolyan_live_activity_state"])


if __name__ == "__main__":
    unittest.main()
