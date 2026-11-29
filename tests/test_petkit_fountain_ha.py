# Copyright (c) 2026 Alex Ultra
"""Run the actual fountain notification YAML in the Home Assistant script engine."""

from __future__ import annotations

import asyncio
import copy
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml
from homeassistant import loader
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import frame
from homeassistant.helpers import trigger as trigger_helper
from homeassistant.helpers.script import Script, script_stack_cv

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = yaml.safe_load((ROOT / "packages/petkit_fountain.yaml").read_text())
WATER = "binary_sensor.petkit_ctw3_100_warning_water_missing"
CONNECTED = "binary_sensor.petkit_fountain_connected"
BATTERY = "binary_sensor.petkit_ctw3_100_low_battery"


class FountainIncidentTests(unittest.IsolatedAsyncioTestCase):
    """Keep problem claims and notification delivery separate from unknown data."""

    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        loader.async_setup(self.hass)
        frame.async_setup(self.hass)
        await trigger_helper.async_setup(self.hass)
        self.calls = []
        self.children = []
        self.child_errors = []
        self.trigger_removers = []
        self.extra_scripts = []
        for domain, services in {
            "input_boolean": ("turn_on", "turn_off"),
            "persistent_notification": ("create", "dismiss"),
            "notify": ("mobile_app_echowhiskey536",),
            "script": ("turn_on",),
            "remote_announcements": ("announce_text",),
        }.items():
            for service in services:
                self.hass.services.async_register(domain, service, self.record)
        self.incident = Script(
            self.hass,
            cv.SCRIPT_SCHEMA(PACKAGE["script"]["petkit_fountain_problem"]["sequence"]),
            "Fountain incident",
            "script",
            script_mode=PACKAGE["script"]["petkit_fountain_problem"]["mode"],
            max_runs=20,
        )
        self.voice = Script(
            self.hass,
            cv.SCRIPT_SCHEMA(PACKAGE["script"]["petkit_fountain_voice"]["sequence"]),
            "Fountain voice",
            "script",
        )
        self.mobile = Script(
            self.hass,
            cv.SCRIPT_SCHEMA(PACKAGE["script"]["petkit_fountain_mobile"]["sequence"]),
            "Optional mobile notification",
            "script",
            script_mode=PACKAGE["script"]["petkit_fountain_mobile"]["mode"],
            max_runs=20,
        )
        self.actions = Script(
            self.hass,
            cv.SCRIPT_SCHEMA(
                PACKAGE["automation"][0].get("conditions", [])
                + PACKAGE["automation"][0]["actions"]
            ),
            "Fountain event",
            "automation",
            script_mode=PACKAGE["automation"][0]["mode"],
            max_runs=20,
        )

        async def incident(call) -> None:
            await self.incident.async_run(dict(call.data), call.context)

        self.hass.services.async_register("script", "petkit_fountain_problem", incident)

    async def asyncTearDown(self) -> None:
        for remove in self.trigger_removers:
            remove()
        for script in self.extra_scripts:
            await script.async_stop()
        await self.actions.async_stop()
        await self.incident.async_stop()
        await self.voice.async_stop()
        await self.mobile.async_stop()
        await self.drain_children()
        await self.hass.async_stop(force=True)
        self.temp.cleanup()

    async def record(self, call) -> None:
        self.calls.append((call.domain, call.service, dict(call.data)))
        if call.domain == "input_boolean":
            entity = call.data["entity_id"]
            if isinstance(entity, list):
                entity = entity[0]
            self.hass.states.async_set(
                entity, "on" if call.service == "turn_on" else "off"
            )

        elif (
            call.domain == "script"
            and call.service == "turn_on"
            and call.data.get("entity_id")
            in ("script.petkit_fountain_voice", ["script.petkit_fountain_voice"])
        ):
            await self.voice.async_run(dict(call.data["variables"]), call.context)
        elif (
            call.domain == "script"
            and call.service == "turn_on"
            and call.data.get("entity_id")
            in ("script.petkit_fountain_mobile", ["script.petkit_fountain_mobile"])
        ):
            # Match script.turn_on(wait=False): the child has its own script stack.
            async def detached() -> None:
                script_stack_cv.set([])
                await self.mobile.async_run(dict(call.data["variables"]), call.context)

            self.children.append(asyncio.create_task(detached()))

    async def drain_children(self) -> None:
        while self.children:
            tasks, self.children = self.children, []
            results = await asyncio.gather(*tasks, return_exceptions=True)
            self.child_errors.extend(
                result for result in results if isinstance(result, BaseException)
            )

    async def dispatch(self, key="water", **options: Any) -> None:
        entity = CONNECTED if key == "connection" else WATER
        state = self.hass.states.get(entity)
        active = "off" if key == "connection" else "on"
        await self.incident.async_run(
            {
                "key": key,
                "observed_state": state.state,
                "allow_new": state.state == active,
                "condition_last_changed": state.last_changed.isoformat(),
                **options,
            },
            Context(),
        )
        await self.drain_children()

    def transition(self, entity: str, state: str, trigger_id: str) -> dict:
        before = self.hass.states.get(entity)
        self.hass.states.async_set(entity, state)
        return {
            "id": trigger_id,
            "entity_id": entity,
            "from_state": before,
            "to_state": self.hass.states.get(entity),
        }

    async def event(self, trigger: dict) -> None:
        await self.actions.async_run({"trigger": trigger}, Context())
        await self.drain_children()

    def pushes(self, tag: str) -> list[dict]:
        return [
            data
            for domain, _, data in self.calls
            if domain == "notify" and data["data"]["tag"] == tag
        ]

    def block_first_incident(self) -> tuple[asyncio.Event, asyncio.Event]:
        blocked, release = asyncio.Event(), asyncio.Event()

        async def create(call) -> None:
            await self.record(call)
            if not blocked.is_set():
                blocked.set()
                await release.wait()

        self.hass.services.async_register("persistent_notification", "create", create)
        return blocked, release

    def count(self, domain, service, *, message=None) -> int:
        return sum(
            item_domain == domain
            and item_service == service
            and (message is None or data.get("message") == message)
            for item_domain, item_service, data in self.calls
        )

    async def test_new_problem_notifies_once_and_recovery_clears_both_channels(
        self,
    ) -> None:
        self.hass.states.async_set(WATER, "on")
        await self.dispatch(voice=True)
        await self.dispatch(voice=True)
        pushes = [data for domain, service, data in self.calls if domain == "notify"]
        self.assertEqual(len(pushes), 2)
        self.assertNotIn("push", pushes[0]["data"])
        self.assertEqual(pushes[1]["data"]["push"]["interruption-level"], "passive")
        self.assertEqual(pushes[0]["data"]["tag"], pushes[1]["data"]["tag"])
        self.assertEqual(self.count("remote_announcements", "announce_text"), 1)
        self.hass.states.async_set(WATER, "off")
        await self.dispatch()
        self.assertEqual(self.count("persistent_notification", "dismiss"), 1)
        self.assertEqual(
            self.count(
                "notify", "mobile_app_echowhiskey536", message="clear_notification"
            ),
            1,
        )
        self.assertEqual(
            self.hass.states.get("input_boolean.petkit_fountain_seen_water").state,
            "off",
        )
        self.hass.states.async_set(WATER, "on")
        await self.dispatch(voice=True)
        self.assertEqual(self.count("remote_announcements", "announce_text"), 2)

    async def test_unknown_relabels_mobile_incident_and_reconnect_is_a_silent_update(
        self,
    ) -> None:
        self.hass.states.async_set(WATER, "on")
        await self.dispatch(voice=True)
        self.hass.states.async_set(WATER, "unavailable")
        await self.dispatch(voice=True)
        self.assertEqual(self.count("persistent_notification", "dismiss"), 1)
        self.assertEqual(
            self.hass.states.get("input_boolean.petkit_fountain_seen_water").state, "on"
        )
        self.hass.states.async_set(WATER, "on")
        await self.dispatch(voice=True)
        self.assertEqual(self.count("remote_announcements", "announce_text"), 1)
        pushes = [data for domain, service, data in self.calls if domain == "notify"]
        self.assertEqual(len(pushes), 3)
        self.assertIn("Свежих данных сейчас нет", pushes[1]["message"])
        self.assertNotEqual(pushes[1]["message"], "clear_notification")
        for update in pushes[1:]:
            self.assertEqual(update["data"]["tag"], "petkit_fountain_water")
            self.assertEqual(update["data"]["importance"], "low")
            self.assertTrue(update["data"]["alert_once"])
            self.assertEqual(update["data"]["push"]["interruption-level"], "passive")

    async def test_startup_reconciliation_does_not_create_unqualified_warnings(
        self,
    ) -> None:
        for state in ("unknown", "on"):
            self.hass.states.async_set(WATER, state)
            await self.dispatch(voice=False, allow_new=False)
        self.assertEqual(self.count("persistent_notification", "create"), 0)
        self.assertEqual(self.count("notify", "mobile_app_echowhiskey536"), 0)
        self.assertEqual(self.count("remote_announcements", "announce_text"), 0)

    async def test_startup_disconnection_is_not_new_loss_and_real_loss_is_distinct(
        self,
    ) -> None:
        self.hass.states.async_set(CONNECTED, "off")
        await self.dispatch("connection", allow_new=False, voice=False)
        self.assertEqual(self.count("persistent_notification", "create"), 0)
        await self.dispatch("connection", allow_new=True, voice=True)
        creates = [
            data
            for domain, service, data in self.calls
            if domain == "persistent_notification" and service == "create"
        ]
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0]["notification_id"], "petkit_fountain_connection")
        self.assertIn("нехватке воды", creates[0]["message"])
        self.assertIsNone(
            self.hass.states.get("input_boolean.petkit_fountain_seen_water")
        )

    async def test_already_recovered_condition_cannot_emit_a_queued_problem(
        self,
    ) -> None:
        self.hass.states.async_set(WATER, "off")
        await self.dispatch(voice=True)
        self.assertEqual(self.count("persistent_notification", "create"), 0)
        self.assertEqual(self.count("remote_announcements", "announce_text"), 0)

    async def test_real_trigger_actions_suppress_reconnection_voice(self) -> None:
        self.hass.states.async_set(WATER, "unknown")
        await self.event(self.transition(WATER, "on", "problem"))
        self.assertEqual(self.count("remote_announcements", "announce_text"), 0)
        self.assertEqual(self.count("notify", "mobile_app_echowhiskey536"), 1)

    async def test_queued_recovery_cannot_create_a_new_unqualified_incident(
        self,
    ) -> None:
        blocked, release = self.block_first_incident()
        self.hass.states.async_set(BATTERY, "off")
        first = asyncio.create_task(
            self.event(self.transition(BATTERY, "on", "problem"))
        )
        await asyncio.wait_for(blocked.wait(), 5)
        self.hass.states.async_set(WATER, "on")
        recovery = asyncio.create_task(
            self.event(self.transition(WATER, "off", "recovery"))
        )
        self.hass.states.async_set(WATER, "on")
        release.set()
        await asyncio.wait_for(asyncio.gather(first, recovery), 5)
        self.assertEqual(self.pushes("petkit_fountain_water"), [])

    async def test_queued_qualified_warning_cannot_adopt_a_new_active_epoch(
        self,
    ) -> None:
        blocked, release = self.block_first_incident()
        self.hass.states.async_set(BATTERY, "off")
        first = asyncio.create_task(
            self.event(self.transition(BATTERY, "on", "problem"))
        )
        await asyncio.wait_for(blocked.wait(), 5)
        self.hass.states.async_set(WATER, "off")
        stale = asyncio.create_task(self.event(self.transition(WATER, "on", "problem")))
        self.hass.states.async_set(WATER, "off")
        self.hass.states.async_set(WATER, "on")
        release.set()
        await asyncio.wait_for(asyncio.gather(first, stale), 5)
        self.assertEqual(self.pushes("petkit_fountain_water"), [])
        self.assertFalse(
            any(
                data["condition_entity"] == WATER
                for domain, _, data in self.calls
                if domain == "remote_announcements"
            )
        )

    async def test_queued_confirmed_recovery_allows_the_next_qualified_incident(
        self,
    ) -> None:
        blocked, release = self.block_first_incident()
        self.hass.states.async_set(WATER, "off")
        first_trigger = self.transition(WATER, "on", "problem")
        first = asyncio.create_task(self.event(first_trigger))
        await asyncio.wait_for(blocked.wait(), 5)
        recovery = asyncio.create_task(
            self.event(self.transition(WATER, "off", "recovery"))
        )
        next_trigger = self.transition(WATER, "on", "problem")
        subsequent = asyncio.create_task(self.event(next_trigger))
        release.set()
        await asyncio.wait_for(asyncio.gather(first, recovery, subsequent), 5)
        pushes = self.pushes("petkit_fountain_water")
        self.assertEqual(len(pushes), 3)
        self.assertEqual(pushes[1]["message"], "clear_notification")
        self.assertNotIn("alert_once", pushes[0]["data"])
        self.assertNotIn("alert_once", pushes[2]["data"])
        speech = [
            data for domain, _, data in self.calls if domain == "remote_announcements"
        ]
        self.assertEqual(
            [data["condition_last_changed"] for data in speech],
            [
                first_trigger["to_state"].last_changed.isoformat(),
                next_trigger["to_state"].last_changed.isoformat(),
            ],
        )
        self.assertNotEqual(
            speech[0]["condition_last_changed"], speech[1]["condition_last_changed"]
        )

    async def startup_warning(self) -> tuple[Script, asyncio.Event]:
        sequence = copy.deepcopy(PACKAGE["automation"][2]["actions"])
        started = asyncio.Event()

        async def ready(_call) -> None:
            started.set()

        self.hass.services.async_register("test", "startup_wait_ready", ready)
        wait_index = next(
            index for index, action in enumerate(sequence) if "wait_template" in action
        )
        # Keep the actual wait/state-change semantics, shortening only its duration.
        sequence[wait_index]["timeout"] = {"milliseconds": 50}
        sequence.insert(wait_index, {"action": "test.startup_wait_ready"})
        return (
            Script(
                self.hass,
                cv.SCRIPT_SCHEMA(sequence),
                "Startup warning",
                "script",
            ),
            started,
        )

    async def test_startup_warning_waits_before_notifying_without_voice(self) -> None:
        self.hass.states.async_set(WATER, "on")
        script, started = await self.startup_warning()
        pending = asyncio.create_task(
            script.async_run({"key": "water", "entity": WATER}, Context())
        )
        await asyncio.wait_for(started.wait(), 5)
        self.assertEqual(self.pushes("petkit_fountain_water"), [])
        await pending
        await self.drain_children()
        self.assertEqual(len(self.pushes("petkit_fountain_water")), 1)
        self.assertEqual(self.count("remote_announcements", "announce_text"), 0)

    async def test_transient_startup_warning_does_not_notify(self) -> None:
        self.hass.states.async_set(WATER, "on")
        script, started = await self.startup_warning()
        pending = asyncio.create_task(
            script.async_run({"key": "water", "entity": WATER}, Context())
        )
        await asyncio.wait_for(started.wait(), 5)
        self.hass.states.async_set(WATER, "off")
        await pending
        self.assertEqual(self.pushes("petkit_fountain_water"), [])

    async def test_startup_wait_cannot_adopt_another_active_epoch(self) -> None:
        self.hass.states.async_set(WATER, "on")
        script, started = await self.startup_warning()
        pending = asyncio.create_task(
            script.async_run({"key": "water", "entity": WATER}, Context())
        )
        await asyncio.wait_for(started.wait(), 5)
        self.hass.states.async_set(WATER, "off")
        self.hass.states.async_set(WATER, "on")
        await pending
        self.assertEqual(self.pushes("petkit_fountain_water"), [])

    async def startup_grace(self, ready: asyncio.Event | None = None) -> Script:
        async def incident(call) -> None:
            await self.incident.async_run(dict(call.data), call.context)

        self.hass.services.async_register("script", "petkit_fountain_problem", incident)
        sequence = copy.deepcopy(PACKAGE["automation"][1]["actions"])
        # Exercise the production wait/action semantics without sleeping 10 minutes.
        wait_index = next(
            index
            for index, action in enumerate(sequence)
            if "wait_for_trigger" in action
        )
        sequence[wait_index]["timeout"] = {"milliseconds": 100}

        @callback
        def changed() -> None:
            if ready is not None and script.last_action == "wait for trigger":
                ready.set()

        script = Script(
            self.hass,
            cv.SCRIPT_SCHEMA(sequence),
            "Startup grace",
            "automation",
            change_listener=changed,
        )
        return script

    async def test_startup_offline_after_grace_creates_only_connection_notification(
        self,
    ) -> None:
        self.hass.states.async_set(CONNECTED, "off")
        script = await self.startup_grace()
        await script.async_run({}, Context())
        await self.drain_children()
        creates = [
            data
            for domain, service, data in self.calls
            if domain == "persistent_notification" and service == "create"
        ]
        self.assertEqual(
            [data["notification_id"] for data in creates],
            ["petkit_fountain_connection"],
        )
        self.assertEqual(self.count("remote_announcements", "announce_text"), 0)

    async def test_connection_recovery_during_startup_grace_cancels_notification(
        self,
    ) -> None:
        self.hass.states.async_set(CONNECTED, "off")
        ready = asyncio.Event()
        script = await self.startup_grace(ready)
        pending = asyncio.create_task(script.async_run({}, Context()))
        await asyncio.wait_for(ready.wait(), 5)
        self.hass.states.async_set(CONNECTED, "on")
        await pending
        self.assertEqual(self.count("persistent_notification", "create"), 0)
        self.assertEqual(self.count("notify", "mobile_app_echowhiskey536"), 0)

    async def test_connection_on_off_burst_cancels_the_old_startup_grace(self) -> None:
        self.hass.states.async_set(CONNECTED, "off")
        ready = asyncio.Event()
        script = await self.startup_grace(ready)
        pending = asyncio.create_task(script.async_run({}, Context()))
        await asyncio.wait_for(ready.wait(), 5)
        # Both events arrive before the wait can sample the final current state.
        self.hass.states.async_set(CONNECTED, "on")
        self.hass.states.async_set(CONNECTED, "off")
        await pending
        self.assertEqual(self.count("persistent_notification", "create"), 0)
        self.assertEqual(self.count("notify", "mobile_app_echowhiskey536"), 0)

    async def test_connected_startup_does_not_begin_an_offline_grace(self) -> None:
        self.hass.states.async_set(CONNECTED, "on")
        ready = asyncio.Event()
        script = await self.startup_grace(ready)
        await script.async_run({}, Context())
        self.assertFalse(ready.is_set())
        self.assertEqual(self.count("notify", "mobile_app_echowhiskey536"), 0)

    async def attach_automation(
        self,
        index: int,
        *,
        trigger_id: str | None = None,
        event_type: str | None = None,
    ) -> asyncio.Event:
        """Use native HA trigger registration with the production action sequence."""
        automation = copy.deepcopy(PACKAGE["automation"][index])
        sequence = automation.get("conditions", []) + automation["actions"]
        for action in sequence:
            if "wait_for_trigger" in action or "wait_template" in action:
                action["timeout"] = {"milliseconds": 100}
        script = Script(
            self.hass,
            cv.SCRIPT_SCHEMA(sequence),
            "Fountain lifecycle",
            "automation",
            script_mode=automation.get("mode", "single"),
            max_runs=20,
        )
        self.extra_scripts.append(script)
        completed = asyncio.Event()

        async def run(variables, context=None) -> None:
            try:
                await script.async_run(
                    {**automation.get("variables", {}), **variables},
                    context or Context(),
                )
                await self.drain_children()
            finally:
                completed.set()

        selected = [
            item
            for item in automation["triggers"]
            if (trigger_id is None or item.get("id") == trigger_id)
            and (event_type is None or item.get("event_type") == event_type)
        ]
        self.assertTrue(selected)
        for item in selected:
            item["platform"] = item.pop("trigger")
            if "for" in item:
                item["for"] = {"milliseconds": 100}
        config = await trigger_helper.async_validate_trigger_config(self.hass, selected)
        remove = await trigger_helper.async_initialize_triggers(
            self.hass,
            config,
            run,
            "automation",
            "Fountain lifecycle",
            lambda *_args, **_kwargs: None,
        )
        self.assertIsNotNone(remove)
        self.trigger_removers.append(remove)
        return completed

    async def test_missing_mobile_service_does_not_block_voice_or_latch_recovery(
        self,
    ) -> None:
        self.hass.services.async_remove("notify", "mobile_app_echowhiskey536")
        self.hass.states.async_set(WATER, "on")
        await self.dispatch(voice=True)
        self.assertEqual(self.count("persistent_notification", "create"), 1)
        self.assertEqual(self.count("remote_announcements", "announce_text"), 1)
        self.assertEqual(
            self.hass.states.get("input_boolean.petkit_fountain_seen_water").state, "on"
        )
        self.hass.states.async_set(WATER, "off")
        await self.dispatch()
        self.assertEqual(self.count("persistent_notification", "dismiss"), 1)
        self.assertEqual(
            self.hass.states.get("input_boolean.petkit_fountain_seen_water").state,
            "off",
        )
        self.hass.states.async_set(WATER, "on")
        await self.dispatch(voice=True)
        self.assertEqual(self.count("remote_announcements", "announce_text"), 2)
        self.assertEqual(self.count("notify", "mobile_app_echowhiskey536"), 0)

    async def test_native_state_removal_relabels_the_incident_without_recovery(
        self,
    ) -> None:
        self.hass.states.async_set(WATER, "on")
        await self.dispatch(voice=False)
        self.calls.clear()
        completed = await self.attach_automation(0, trigger_id="state_removed")
        self.hass.states.async_remove(WATER)
        await asyncio.wait_for(completed.wait(), 5)
        self.assertEqual(self.count("persistent_notification", "dismiss"), 1)
        self.assertEqual(
            self.hass.states.get("input_boolean.petkit_fountain_seen_water").state, "on"
        )
        pushes = self.pushes("petkit_fountain_water")
        self.assertEqual(len(pushes), 1)
        self.assertNotEqual(pushes[0]["message"], "clear_notification")
        self.assertIn("Свежих данных сейчас нет", pushes[0]["message"])
        self.assertTrue(pushes[0]["data"]["alert_once"])
        self.assertEqual(self.count("remote_announcements", "announce_text"), 0)

    async def test_automation_reload_requalifies_an_existing_warning_silently(
        self,
    ) -> None:
        self.hass.states.async_set(WATER, "on")
        self.hass.states.async_set(CONNECTED, "on")
        reconcile = await self.attach_automation(0, event_type="automation_reloaded")
        qualify = await self.attach_automation(2, event_type="automation_reloaded")
        self.hass.bus.async_fire("automation_reloaded")
        await asyncio.wait_for(asyncio.gather(reconcile.wait(), qualify.wait()), 5)
        self.assertEqual(len(self.pushes("petkit_fountain_water")), 1)
        self.assertEqual(self.count("remote_announcements", "announce_text"), 0)

    async def test_automation_reload_requalifies_existing_disconnection_silently(
        self,
    ) -> None:
        self.hass.states.async_set(CONNECTED, "off")
        completed = await self.attach_automation(1, event_type="automation_reloaded")
        self.hass.bus.async_fire("automation_reloaded")
        await asyncio.wait_for(completed.wait(), 5)
        self.assertEqual(len(self.pushes("petkit_fountain_connection")), 1)
        self.assertEqual(self.count("remote_announcements", "announce_text"), 0)

    async def test_recreated_offline_helper_qualifies_without_voice(self) -> None:
        completed = await self.attach_automation(0, trigger_id="connection_problem")
        self.assertIsNone(self.hass.states.get(CONNECTED))
        self.hass.states.async_set(CONNECTED, "off")
        await asyncio.wait_for(completed.wait(), 5)
        self.assertEqual(len(self.pushes("petkit_fountain_connection")), 1)
        self.assertEqual(self.count("remote_announcements", "announce_text"), 0)
