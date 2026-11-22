# Copyright (c) 2026 Alex Mextner
"""
Bounded, isolated execution of the real heater YAML conditions and actions.

The runner implements the HA constructs exercised by the old and updated rules.
It evaluates their Jinja templates and service sequences; it never contacts HA.
Run directly with --automations PATH, or let unittest use the repository config.
"""

from __future__ import annotations

import argparse
import ast
import copy
import math
import os
import sys
import tempfile
import unittest
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import jinja2.nativetypes
import yaml

START = "1795314013659"
GUARD = "1795314250795"
RELAY = "switch.grelka"
TEMP = "sensor.ekf_connect_ir_temperatura"
DEADLINE = "input_datetime.bedroom_heater_off_deadline"
CONFIG_PATH = Path(__file__).resolve().parents[1] / "automations.yaml"


@dataclass
class State:
    """Represent one isolated Home Assistant state."""

    state: str
    last_changed: datetime
    attributes: dict = field(default_factory=dict)


class States:
    """Expose the Home Assistant states interface to templates."""

    def __init__(self, world, domain=None) -> None:
        self.world = world
        self.domain = domain

    def __call__(self, entity) -> str:
        return self.world.states.get(entity, State("unknown", self.world.now)).state

    def __getattr__(self, name) -> States | State | None:
        """Resolve a domain or entity using attribute syntax."""
        if self.domain is None:
            return States(self.world, name)
        return self.world.states.get(f"{self.domain}.{name}")


def number(value) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def timestamp(value, default=None) -> float | int | None:
    try:
        if isinstance(value, datetime):
            return value.timestamp()
        if isinstance(value, (int, float)):
            return value
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return default


def seconds(value) -> float:
    if isinstance(value, dict):
        return sum(
            value.get(k, 0) * v
            for k, v in (("hours", 3600), ("minutes", 60), ("seconds", 1))
        )
    h, m, s = map(float, value.split(":"))
    return h * 3600 + m * 60 + s


class World:
    """Interpret the YAML constructs used by the heater rules."""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 22, 9, 15, tzinfo=UTC)
        self.states = {}
        self.calls = []
        self.queue = []
        self.config = {
            str(a["id"]): a
            for a in yaml.safe_load(CONFIG_PATH.read_text())
            if str(a.get("id")) in {START, GUARD}
        }
        self.env = jinja2.nativetypes.NativeEnvironment(
            undefined=jinja2.StrictUndefined
        )
        self.env.globals.update(
            states=States(self),
            is_state=lambda e, s: States(self)(e) == s,
            state_attr=lambda e, a: self.states.get(
                e, State("unknown", self.now)
            ).attributes.get(a),
            as_timestamp=timestamp,
            is_number=number,
            now=lambda: self.now,
        )
        self.set(RELAY, "off", age=3600)
        self.set(TEMP, "19")
        self.set("sensor.kettle_water_temperature", "19")
        self.set("person.ultra", "home", age=600)
        self.set("person.lena", "not_home", age=600)
        self.deadline(self.now.timestamp() - 3600)

    def set(self, entity, value, age=0, attributes=None) -> None:
        self.states[entity] = State(
            str(value), self.now - timedelta(seconds=age), attributes or {}
        )

    def deadline(self, value) -> None:
        if value is None:
            self.set(DEADLINE, "unknown")
        else:
            self.set(
                DEADLINE,
                datetime.fromtimestamp(value, UTC).isoformat(),
                attributes={"timestamp": value},
            )

    def render(self, value, variables) -> object:
        if isinstance(value, str) and ("{{" in value or "{%" in value):
            result = self.env.from_string(value).render(variables)
            if isinstance(result, str):
                # HA strips the rendered text before parsing native booleans.
                try:
                    return ast.literal_eval(result.strip())
                except (ValueError, SyntaxError):
                    return result.strip()
            return result
        return value

    def condition(self, c, variables) -> bool:
        if isinstance(c, list):
            return all(self.condition(x, variables) for x in c)
        if isinstance(c, str):
            return bool(self.render(c, variables))
        kind = c["condition"]
        if kind == "template":
            return bool(self.render(c["value_template"], variables))
        if kind in ("or", "and"):
            results = [self.condition(x, variables) for x in c["conditions"]]
            return any(results) if kind == "or" else all(results)
        if kind in ("state", "switch.is_on"):
            return self.state_condition(c, kind)
        if kind == "numeric_state":
            return self.numeric_condition(c)
        message = f"Unimplemented condition: {kind}"
        raise AssertionError(message)

    def state_condition(self, c, kind) -> bool:
        entity = c["entity_id"] if kind == "state" else c["target"]["entity_id"]
        required = c["state"] if kind == "state" else "on"
        s = self.states.get(entity, State("unknown", self.now))
        return s.state == required and (
            "for" not in c
            or (self.now - s.last_changed).total_seconds() >= seconds(c["for"])
        )

    def numeric_condition(self, c) -> bool:
        # Native numeric_state converts with float(); finite-value rejection
        # belongs to the separate is_number condition in the real YAML.
        try:
            value = float(States(self)(c["entity_id"]))
        except ValueError:
            value = math.nan
        return ("below" not in c or value < c["below"]) and (
            "above" not in c or value > c["above"]
        )

    def enqueue(self, aid, trigger) -> None:
        config = self.config[aid]
        variables = {"trigger": trigger}
        for key, value in config.get("variables", {}).items():
            variables[key] = self.render(value, variables)
        if self.condition(config.get("conditions", []), variables):
            self.queue.append((config.get("actions", []), variables))

    def fire(self, trigger_id) -> None:
        for t in self.config[GUARD]["triggers"]:
            if t.get("id") == trigger_id:
                self.enqueue(
                    GUARD,
                    SimpleNamespace(id=trigger_id, platform=t["trigger"], now=self.now),
                )
                return

    def morning(self) -> None:
        self.enqueue(START, SimpleNamespace(id="0", platform="time", now=self.now))
        self.drain()

    def change(self, entity, value) -> None:
        old = copy.deepcopy(self.states.get(entity))
        self.set(entity, value)
        new = copy.deepcopy(self.states[entity])
        for t in self.config[GUARD]["triggers"]:
            if t["trigger"] != "state":
                continue
            ids = t.get("entity_id", [])
            ids = [ids] if isinstance(ids, str) else ids
            if (
                entity in ids
                and ("to" not in t or value == t["to"])
                and ("from" not in t or (old is not None and old.state == t["from"]))
            ):
                self.enqueue(
                    GUARD,
                    SimpleNamespace(
                        id=t.get("id", "0"),
                        platform="state",
                        from_state=old,
                        to_state=new,
                    ),
                )

    def actions(self, sequence, variables) -> None:
        for action in sequence:
            if "condition" in action:
                if not self.condition(action, variables):
                    return
            elif "choose" in action:
                self.choose_action(action, variables)
            elif "action" in action:
                self.call_service(action, variables)
            else:
                message = f"Unsupported action: {action}"
                raise AssertionError(message)

    def choose_action(self, action, variables) -> None:
        for choice in action["choose"]:
            if self.condition(choice["conditions"], variables):
                self.actions(choice["sequence"], variables)
                return
        self.actions(action.get("default", []), variables)

    def call_service(self, action, variables) -> None:
        service = action["action"]
        target = action.get("target", {}).get("entity_id")
        data = {k: self.render(v, variables) for k, v in action.get("data", {}).items()}
        self.calls.append((service, target, data))
        if service == "input_datetime.set_datetime":
            value = data.get("timestamp")
            if value is None:
                date_time = data["datetime"]
                if not isinstance(date_time, str):
                    message = "Expected a date/time string"
                    raise TypeError(message)
                value = (
                    datetime.fromisoformat(date_time).replace(tzinfo=UTC).timestamp()
                )
            if not isinstance(value, (int, float)):
                message = "Expected a numeric cutoff timestamp"
                raise TypeError(message)
            self.deadline(int(value))
        elif service in ("switch.turn_on", "switch.turn_off"):
            new = "on" if service.endswith("turn_on") else "off"
            if States(self)(target) != new:
                self.change(target, new)
        else:
            message = f"Unexpected service: {service}"
            raise AssertionError(message)

    def drain(self) -> None:
        count = 0
        while self.queue:
            sequence, variables = self.queue.pop(0)
            self.actions(sequence, variables)
            count += 1
            if count > 20:
                message = "Automation loop"
                raise AssertionError(message)


class HeaterBehavior(unittest.TestCase):
    """Exercise heater YAML without contacting Home Assistant."""

    def test_each_person_stable_home_allows_cold_start(self) -> None:
        for person in ("person.ultra", "person.lena"):
            with self.subTest(person=person):
                w = World()
                for p in ("person.ultra", "person.lena"):
                    w.set(p, "home" if p == person else "not_home", age=300)
                w.morning()
                self.assertEqual(w.states[RELAY].state, "on")
                self.assertEqual(
                    w.states[DEADLINE].attributes.get("timestamp"),
                    w.now.timestamp() + 1200,
                )

    def test_home_299_seconds_does_not_allow_start(self) -> None:
        for person in ("person.ultra", "person.lena"):
            with self.subTest(person=person):
                w = World()
                for p in ("person.ultra", "person.lena"):
                    w.set(p, "home" if p == person else "not_home", age=299)
                w.morning()
                self.assertEqual(w.states[RELAY].state, "off")

    def test_absent_or_unknown_people_do_not_start(self) -> None:
        for value in ("not_home", "unknown", "unavailable"):
            with self.subTest(value=value):
                w = World()
                w.set("person.ultra", value)
                w.set("person.lena", value)
                w.morning()
                self.assertEqual(w.states[RELAY].state, "off")

    def test_ekf_threshold_and_invalid_readings(self) -> None:
        for value in ("20", "25", "nan", "inf", "-inf", "unknown", "unavailable"):
            with self.subTest(value=value):
                w = World()
                w.set(TEMP, value)
                w.morning()
                self.assertEqual(w.states[RELAY].state, "off")

    def test_kettle_does_not_control_start(self) -> None:
        w = World()
        w.set("sensor.kettle_water_temperature", "80")
        w.morning()
        self.assertEqual(w.states[RELAY].state, "on")

    def test_existing_on_cycle_is_not_extended_by_morning(self) -> None:
        w = World()
        w.set(RELAY, "on", age=600)
        end = w.now.timestamp() + 600
        w.deadline(end)
        w.morning()
        self.assertFalse(any(c[0] == "switch.turn_on" for c in w.calls))
        self.assertEqual(w.states[DEADLINE].attributes["timestamp"], end)

    def test_manual_off_on_starts_new_20_minutes(self) -> None:
        w = World()
        w.change(RELAY, "on")
        w.drain()
        w.now += timedelta(seconds=300)
        w.change(RELAY, "off")
        w.drain()
        w.now += timedelta(seconds=10)
        w.change(RELAY, "on")
        w.drain()
        self.assertEqual(
            w.states[DEADLINE].attributes["timestamp"], w.now.timestamp() + 1200
        )

    def test_arm_uses_event_time_not_delayed_queue_time(self) -> None:
        w = World()
        started = w.now.timestamp()
        w.change(RELAY, "on")
        w.now += timedelta(seconds=40)
        w.drain()
        self.assertEqual(w.states[DEADLINE].attributes["timestamp"], started + 1200)

    def test_restart_reload_and_recovery_preserve_remaining_time(self) -> None:
        for trigger in ("startup", "reload", "watchdog", "recovery"):
            with self.subTest(trigger=trigger):
                w = World()
                w.set(RELAY, "on", age=600)
                end = w.now.timestamp() + 600
                w.deadline(end)
                if trigger == "recovery":
                    w.set(RELAY, "unavailable")
                    w.change(RELAY, "on")
                else:
                    w.fire(trigger)
                w.drain()
                self.assertEqual(w.states[RELAY].state, "on")
                self.assertEqual(w.states[DEADLINE].attributes["timestamp"], end)
                self.assertFalse(
                    any(c[0] == "input_datetime.set_datetime" for c in w.calls)
                )

    def test_expired_or_missing_deadline_stops_on_restart_reload_recovery(self) -> None:
        for trigger in ("startup", "reload", "watchdog", "deadline", "recovery"):
            for offset in (-1, 0, None, 3600):
                with self.subTest(trigger=trigger, offset=offset):
                    w = World()
                    w.set(RELAY, "on", age=600)
                    w.deadline(None if offset is None else w.now.timestamp() + offset)
                    if trigger == "recovery":
                        w.set(RELAY, "unavailable")
                        w.change(RELAY, "on")
                    else:
                        w.fire(trigger)
                    w.drain()
                    self.assertEqual(w.states[RELAY].state, "off")

    def test_temperature_guard_is_strict_and_independent_of_presence(self) -> None:
        for value, expected in (
            ("25", "on"),
            ("25.1", "off"),
            ("nan", "off"),
            ("inf", "off"),
            ("unavailable", "off"),
        ):
            with self.subTest(value=value):
                w = World()
                w.set(RELAY, "on", age=20)
                w.deadline(w.now.timestamp() + 1180)
                w.set(TEMP, value)
                w.set("person.ultra", "not_home")
                w.set("person.lena", "not_home")
                w.fire("watchdog")
                w.drain()
                self.assertEqual(w.states[RELAY].state, expected)

    def test_turning_on_when_already_hot_stops_immediately(self) -> None:
        w = World()
        w.set(TEMP, "26")
        w.change(RELAY, "on")
        w.drain()
        self.assertEqual(w.states[RELAY].state, "off")

    def test_stale_queued_guard_does_not_stop_new_cycle(self) -> None:
        w = World()
        w.set(RELAY, "on", age=3600)
        w.fire("watchdog")
        w.change(RELAY, "off")
        w.now += timedelta(seconds=1)
        w.change(RELAY, "on")
        w.drain()
        self.assertEqual(w.states[RELAY].state, "on")
        self.assertEqual(
            w.states[DEADLINE].attributes["timestamp"], w.now.timestamp() + 1200
        )

    def test_late_old_on_event_does_not_reset_current_cycle(self) -> None:
        w = World()
        w.change(RELAY, "on")
        w.change(RELAY, "off")
        w.now += timedelta(seconds=2)
        w.change(RELAY, "on")
        w.drain()
        writes = [c for c in w.calls if c[0] == "input_datetime.set_datetime"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(
            w.states[DEADLINE].attributes["timestamp"], w.now.timestamp() + 1200
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--automations", type=Path, default=CONFIG_PATH)
    args = parser.parse_args()
    CONFIG_PATH = args.automations
    fd, log_name = tempfile.mkstemp(
        prefix="ha-bedroom-heater-test-", suffix=".log", dir="/tmp"
    )
    Path(log_name).chmod(0o600)
    with os.fdopen(fd, "w") as log:

        class Tee:
            """Copy diagnostics to the terminal and private execution log."""

            def write(self, text) -> None:
                terminal = sys.__stderr__
                if terminal is not None:
                    terminal.write(text)
                log.write(text)

            def flush(self) -> None:
                terminal = sys.__stderr__
                if terminal is not None:
                    terminal.flush()
                log.flush()

        print(f"{datetime.now(UTC).isoformat()} Test log: {log_name}", file=Tee())
        result = unittest.TextTestRunner(stream=Tee(), verbosity=2).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(HeaterBehavior)
        )
        print(f"{datetime.now(UTC).isoformat()} Completed; log: {log_name}", file=Tee())
    sys.exit(not result.wasSuccessful())
