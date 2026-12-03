"""Execute the living-room remote package against real HA script/template helpers."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
import tempfile
import unittest

import yaml
from homeassistant import loader
from homeassistant.core import Context, HomeAssistant, State, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, frame, trigger
from homeassistant.helpers.script import Script, script_stack_cv
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util

PACKAGE = Path(__file__).resolve().parents[2] / "packages/universal_remote.yaml"
MODES = list(product(("tv", "projector"), ("off", "on"), ("off", "on")))
AC = "climate.kondei_1"
WEATHER = "weather.forecast_home_assistant"
GLOBUS = "light.gostinaia_globus_socket_1"
TV = "media_player.ue48j5500_ue48j5500"


class UniversalRemoteDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        loader.async_setup(self.hass)
        frame.async_setup(self.hass)
        await trigger.async_setup(self.hass)
        self.doc = yaml.safe_load(PACKAGE.read_text())
        self.calls = []
        self.scripts = {}
        self.automation_scripts = {}
        actions = {
            "ekf_appliances.wake_if_current", "rest_command.host_kodi_text_input",
            "media_player.turn_on", "media_player.turn_off", "media_player.toggle", "media_player.select_source",
            "media_player.media_pause", "media_player.media_play", "media_player.media_play_pause",
            "media_player.media_previous_track", "media_player.media_next_track",
            "media_player.volume_up", "media_player.volume_down",
            "media_player.volume_set", "media_player.volume_mute",
            "remote.turn_on", "remote.turn_off", "remote.send_command", "androidtv_remote.edit_text",
            "button.press", "light.toggle", "climate.set_temperature",
            "climate.set_hvac_mode", "climate.turn_off",
            "input_boolean.turn_on", "input_boolean.turn_off", "input_boolean.toggle",
            "input_text.set_value", "persistent_notification.create", "system_log.write",
            "notify.send_message", "aisis_speaker.send_directive",
            "script.music_remote_command", "script.projector_turn_on",
            "script.projector_turn_off", "input_select.select_option", "timer.start", "timer.cancel", "kodi.call_method", "light.turn_on",
        }

        async def capture(call):
            action = f"{call.domain}.{call.service}"
            data = dict(call.data)
            self.calls.append((action, data))
            targets = data.get("entity_id", [])
            if isinstance(targets, str):
                targets = [targets]
            if action == "androidtv_remote.edit_text":
                # Actual HA entity-platform service response is keyed by entity id.
                return {entity: {"verified": True, "revision": 1} for entity in targets}
            for entity in targets:
                state = self.hass.states.get(entity)
                attrs = dict(state.attributes) if state else {}
                if call.domain == "input_boolean":
                    value = "off" if call.service == "turn_off" else "on"
                    if call.service == "toggle" and state and state.state == "on":
                        value = "off"
                    self.hass.states.async_set(entity, value, attrs)
                elif call.domain == "input_select":
                    self.hass.states.async_set(entity, str(data["option"]), attrs)
                elif call.domain == "timer":
                    self.hass.states.async_set(entity, "active" if call.service == "start" else "idle", attrs)
                elif call.domain == "input_text":
                    config = self.doc["input_text"].get(entity.removeprefix("input_text."), {})
                    if len(str(data["value"])) > config.get("max", 255):
                        raise HomeAssistantError("input_text value exceeds configured maximum")
                    self.hass.states.async_set(entity, str(data["value"]), attrs)
                elif call.domain == "climate":
                    mode = state.state if state else "off"
                    if "temperature" in data:
                        attrs["temperature"] = data["temperature"]
                    if "hvac_mode" in data:
                        mode = data["hvac_mode"]
                    if call.service == "turn_off":
                        mode = "off"
                    self.hass.states.async_set(entity, mode, attrs)

        for action in actions:
            domain, service = action.split(".", 1)
            if action == "androidtv_remote.edit_text":
                self.hass.services.async_register(domain, service, capture, supports_response=SupportsResponse.OPTIONAL)
            else:
                self.hass.services.async_register(domain, service, capture)
        for name, config in self.doc["script"].items():
            script = Script(
                self.hass, cv.SCRIPT_SCHEMA(config["sequence"]), name, "script",
                script_mode=config.get("mode", "single"), max_runs=config.get("max", 10),
            )
            self.scripts[name] = script

            async def run_script(call, script=script):
                # Exact ScriptEntity._async_start_run(wait=True) behavior.
                if stack := script_stack_cv.get():
                    script_stack_cv.set(stack.copy())
                result = await script.async_run(dict(call.data), context=call.context)
                return result.service_response if result else None

            self.hass.services.async_register("script", name, run_script, supports_response=SupportsResponse.OPTIONAL)
        self.background = []
        self.background_by_script = {}
        async def start_script(call):
            for entity in call.data.get("entity_id", []):
                name = entity.split(".", 1)[1]
                variables = call.data.get("variables", {})
                # Exact ScriptEntity._async_start_run(wait=False) behavior.
                script_stack_cv.set([])
                task = self.hass.async_create_task(self.scripts[name].async_run(variables, context=call.context))
                self.background.append(task)
                self.background_by_script.setdefault(name, []).append(task)
        self.hass.services.async_register("script", "turn_on", start_script)
        self.reset()

    async def asyncTearDown(self):
        for script in [*self.automation_scripts.values(), *self.scripts.values()]:
            await script.async_stop()
        await self.hass.async_block_till_done()
        for task in self.background:
            if not task.done(): task.cancel()
        if self.background:
            await asyncio.gather(*self.background, return_exceptions=True)
        self.temp.cleanup()

    def reset(self, mode=("tv", "off", "off"), ac_mode="heat", target=24):
        source, audio, navigation = mode
        self.calls.clear()
        for entity, state in (
            ("input_text.tv_source", "chromecast"), ("input_boolean.audio_mode", audio),
            ("input_select.universal_remote_pair", source),
            ("input_boolean.universal_remote_native_target", navigation),
            ("input_text.universal_remote_input_ms", "0"),
            ("input_text.universal_remote_input_context", "{}"),
            ("input_text.universal_remote_focus_seconds", "60"),
            ("input_text.universal_remote_wake_context", "{}"),
            ("input_text.universal_remote_projector_until_ms", str(int(dt_util.utcnow().timestamp()*1000)+60000)),
            ("timer.universal_remote_projector", "active" if source == "projector" else "idle"),
            ("input_boolean.nav_to_tv", navigation), ("input_boolean.projector_power", "off"),
            ("input_boolean.audio_was_playing", "off"), ("input_text.audio_last_press_ms", "0"),
            ("input_text.ac_last_mode", "cool"), (TV, "off"),
            ("media_player.projector", "off"), ("media_player.televizor", "off"),
            (GLOBUS, "off"),
        ):
            self.hass.states.async_set(entity, state)
        for entity, revision in [(TV, "tv:0"), ("media_player.projector", "projector:0")]:
            self.hass.states.async_set(
                entity, "off", {"power_intent_revision": revision,
                                "last_power_intent": None, "power_sync_target": None}
            )
        self.hass.states.async_set(
            AC, ac_mode, {"temperature": target, "min_temp": 16, "max_temp": 30,
                         "target_temp_step": 1, "current_temperature": 20.7},
        )
        self.weather(18.3)

    def weather(self, value, unit="°C", state="sunny"):
        self.hass.states.async_set(
            WEATHER, state, {"temperature": value, "temperature_unit": unit}
        )

    async def run_automation(self, identity, button, **variables):
        config = next(item for item in self.doc["automation"] if item["id"] == identity)
        now = dt_util.utcnow()
        previous = State(
            "event.ekf_universal_remote", (now - timedelta(seconds=1)).isoformat(),
            {"event_type": "info", "last_received": now.timestamp() - 1,
             "receiver_enabled": True},
            last_updated=now - timedelta(seconds=1),
        )
        current = State(
            "event.ekf_universal_remote", now.isoformat(),
            {"event_type": button, "last_received": now.timestamp(), "receiver_enabled": True},
        )
        trigger = {"platform": "state", "entity_id": current.entity_id,
                   "from_state": previous, "to_state": current}
        trigger = variables.pop("trigger_override", trigger)
        sequence = []
        if config.get("variables"):
            sequence.append({"variables": config["variables"]})
        sequence.extend(config.get("condition", []))
        sequence.extend(config["action"])
        if identity not in self.automation_scripts:
            self.automation_scripts[identity] = Script(
                self.hass, cv.SCRIPT_SCHEMA(sequence), identity, "automation",
                script_mode=config.get("mode", "single"), max_runs=config.get("max", 10),
            )
        await self.automation_scripts[identity].async_run(
            {"trigger": trigger, **variables}, context=Context()
        )

    def appliance_calls(self):
        return [item for item in self.calls if item[0].split(".")[0] in
                {"climate", "light", "media_player", "remote", "button", "kodi", "ekf_appliances", "rest_command", "androidtv_remote"} or
                item[0] in {"script.projector_turn_on", "script.projector_turn_off",
                            "script.music_remote_command", "persistent_notification.create"}]

    async def test_channel_changes_ac_target_in_every_display_audio_and_navigation_mode(self):
        for mode, button, target in product(MODES, ("channel_up", "channel_down"), (24,)):
            with self.subTest(mode=mode, button=button):
                self.reset(mode, target=target)
                await self.run_automation("universal_remote_dispatcher", button)
                wanted = 25 if button == "channel_up" else 23
                self.assertEqual(self.appliance_calls(), [
                    ("climate.set_temperature", {"entity_id": [AC], "temperature": wanted})
                ])
                self.assertEqual(self.hass.states.get("input_boolean.audio_mode").state, mode[1])

    async def test_channel_keeps_off_mode_and_does_not_repeat_a_bound_value(self):
        for ac_mode, target, button, wanted in [
            ("off", 24, "channel_up", 25), ("off", 24, "channel_down", 23),
            ("heat", 30, "channel_up", None), ("cool", 16, "channel_down", None),
        ]:
            with self.subTest(ac_mode=ac_mode, target=target, button=button):
                self.reset(ac_mode=ac_mode, target=target)
                await self.run_automation("universal_remote_dispatcher", button)
                expected = [] if wanted is None else [
                    ("climate.set_temperature", {"entity_id": [AC], "temperature": wanted})
                ]
                self.assertEqual(self.appliance_calls(), expected)
                self.assertEqual(self.hass.states.get(AC).state, ac_mode)

    async def test_smart_toggles_the_existing_globus_in_every_mode(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                self.reset(mode)
                await self.run_automation("universal_remote_dispatcher", "smart")
                self.assertEqual(self.appliance_calls(), [
                    ("light.toggle", {"entity_id": [GLOBUS]})
                ])
                self.assertEqual(self.hass.states.get("input_boolean.audio_mode").state, mode[1])

    async def test_power_uses_only_the_selected_display_in_every_mode(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                self.reset(mode)
                await self.run_automation("universal_remote_dispatcher", "power")
                target = "media_player.projector" if mode[0] == "projector" else TV
                self.assertEqual(self.appliance_calls(), [
                    ("media_player.toggle", {"entity_id": [target]})
                ])
                self.assertEqual(self.hass.states.get("input_boolean.audio_mode").state, mode[1])

    async def test_amazon_turns_on_once_at_24_using_outdoor_temperature_in_every_mode(self):
        for mode, outdoor in product(MODES, (23.9, 24.0, 30.0)):
            wanted = "heat" if outdoor == 23.9 else "cool"
            with self.subTest(mode=mode, outdoor=outdoor):
                self.reset(mode, ac_mode="off", target=30)
                self.weather(outdoor)
                await self.run_automation("universal_remote_dispatcher", "prime")
                await self.run_automation("universal_remote_prime", "prime")
                self.assertEqual(self.appliance_calls(), [
                    ("climate.set_temperature",
                     {"entity_id": [AC], "temperature": 24, "hvac_mode": wanted})
                ])
                self.assertEqual(self.hass.states.get("input_boolean.audio_mode").state, mode[1])

    async def test_amazon_turns_off_once_in_every_mode(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                self.reset(mode, ac_mode="heat", target=30)
                await self.run_automation("universal_remote_dispatcher", "prime")
                await self.run_automation("universal_remote_prime", "prime")
                self.assertEqual(self.appliance_calls(), [
                    ("climate.turn_off", {"entity_id": [AC]})
                ])

    async def test_amazon_hold_does_not_add_a_second_command_or_change_mode(self):
        self.reset(ac_mode="off", target=30)
        await self.run_automation("universal_remote_prime", "prime")
        await self.run_automation("universal_remote_prime", "prime_hold")
        self.assertEqual(self.appliance_calls(), [
            ("climate.set_temperature",
             {"entity_id": [AC], "temperature": 24, "hvac_mode": "heat"})
        ])

    async def test_amazon_does_not_guess_from_room_temperature_when_weather_is_missing(self):
        for value, state, unit in [(None, "sunny", "°C"), ("unknown", "sunny", "°C"),
                                   (18, "unavailable", "°C"), (18, "sunny", "invalid")]:
            with self.subTest(value=value, state=state, unit=unit):
                self.reset(ac_mode="off")
                self.weather(value, unit, state)
                await self.run_automation("universal_remote_prime", "prime")
                errors = [data for action, data in self.calls
                          if action == "system_log.write" and data.get("level") == "error"]
                self.assertEqual(len(errors), 1)
                self.assertEqual([x for x in self.calls if x[0].startswith("climate.")], [])

    async def test_calendar_does_not_override_an_explicit_heat_command(self):
        self.reset(ac_mode="heat", target=24)
        now = datetime(2026, 6, 15, 12, tzinfo=timezone.utc)
        trigger = {
            "platform": "state",
            "from_state": State(AC, "off"), "to_state": self.hass.states.get(AC),
        }
        for config in self.doc["automation"]:
            if any(t.get("entity_id") == AC for t in config.get("trigger", [])):
                sequence = config.get("condition", []) + config["action"]
                script = Script(self.hass, cv.SCRIPT_SCHEMA(sequence), config["id"], "automation")
                await script.async_run({"trigger": trigger, "now": lambda: now}, context=Context())
        self.assertEqual([x for x in self.calls if x[0].startswith("climate.")], [])

    async def test_audio_controls_use_the_music_owner_router(self):
        for button, command, extra in [
            ("left", "previous", {}), ("next", "next", {}),
            ("play", "play_pause", {}), ("volume_up", "volume_up", {}),
            ("down", "volume_down", {}), ("1", "volume_set", {"volume_level": 0.1}),
            ("9", "volume_set", {"volume_level": 0.9}),
            ("info", "info", {}), ("apple_tv", "bluetooth_enable", {}),
        ]:
            with self.subTest(button=button):
                self.reset(("tv", "on", "off"))
                await self.scripts["audio_mode_dispatch"].async_run({"button": button}, context=Context())
                calls = [x for x in self.appliance_calls()
                         if x[0] != "script.music_remote_command" or
                         x[1].get("command") not in {"beep_on", "beep_off"}]
                self.assertEqual(calls, [("script.music_remote_command", {"command": command, **extra})])

    async def test_diagnostic_attribute_updates_do_not_replay_any_remote_automation(self):
        now = dt_util.utcnow()
        for identity, button in [
            ("universal_remote_dispatcher", "smart"), ("universal_remote_prime", "prime"),
            ("universal_remote_disney", "disney"),
        ]:
            with self.subTest(automation=identity):
                self.reset()
                attrs = {"event_type": button, "last_received": now.timestamp() - 1,
                         "receiver_enabled": True, "last_error": None}
                old = State("event.ekf_universal_remote", (now - timedelta(seconds=1)).isoformat(), attrs)
                current = State(old.entity_id, old.state, {**attrs, "last_rearmed": now.timestamp()})
                await self.run_automation(identity, button, trigger_override={
                    "platform": "state", "entity_id": old.entity_id,
                    "from_state": old, "to_state": current,
                })
                self.assertEqual(self.calls, [])

    async def test_first_fresh_event_after_unknown_passes_each_remote_guard(self):
        now = dt_util.utcnow()
        for identity, button in [
            ("universal_remote_dispatcher", "smart"), ("universal_remote_prime", "prime"),
            ("universal_remote_disney", "disney"),
        ]:
            with self.subTest(automation=identity):
                old = State("event.ekf_universal_remote", "unknown",
                            last_updated=now - timedelta(seconds=1))
                current = State(old.entity_id, now.isoformat(), {
                    "event_type": button, "last_received": now.timestamp(),
                    "receiver_enabled": True,
                })
                config = next(item for item in self.doc["automation"] if item["id"] == identity)
                guard = Template(config["condition"][0]["value_template"], self.hass)
                self.assertIs(guard.async_render({
                    "trigger": {"from_state": old, "to_state": current}
                }), True)

    async def test_normal_transport_never_falls_back_to_speaker(self):
        for pair, native, state, button in product(
            ("tv", "projector"), ("off", "on"),
            ("off", "idle", "on", "playing", "paused", "buffering"),
            ("play", "prev", "next", "volume_up", "volume_down", "mute"),
        ):
            with self.subTest(pair=pair, native=native, state=state, button=button):
                self.reset((pair, "off", native))
                self.hass.states.async_set(TV, state, {"is_volume_muted": False})
                self.hass.states.async_set("media_player.projector", state)
                self.hass.states.async_set("media_player.home", state, {"is_volume_muted": False})
                self.hass.states.async_set("media_player.ue48j5500_ue48j5500_network", state, {"is_volume_muted": False})
                await self.run_automation("universal_remote_dispatcher", button)
                self.assertFalse(any(x[0] == "script.music_remote_command" for x in self.calls))
                calls = self.appliance_calls()
                self.assertEqual(len(calls), 1)
                if button.startswith("volume") or button == "mute":
                    target = ("button.projector_" + {"volume_up": "vol_up", "volume_down": "vol_down", "mute": "mute"}[button]
                              if pair == "projector" and native == "on"
                              else "media_player.home" if pair == "projector"
                              else "remote.ue48j5500_ue48j5500" if native == "on" else TV)
                else:
                    target = "media_player.home" if pair == "projector" else TV
                self.assertEqual(calls[0][1].get("entity_id"), [target])

    async def test_input_single_switches_pair_without_power_action(self):
        self.reset()
        await self.scripts["remote_modes_prepare"].async_run({"button": "input"}, context=Context())
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "tv")
        await asyncio.sleep(1.1)
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "projector")
        self.assertEqual(self.hass.states.get("input_boolean.universal_remote_native_target").state, "off")
        self.assertEqual(self.appliance_calls(), [])

    async def test_input_double_keeps_pair_and_toggles_native_target(self):
        for pair in ("tv", "projector"):
            self.reset((pair, "off", "off"))
            await self.scripts["remote_modes_prepare"].async_run({"button": "input"}, context=Context())
            stamp = int(self.hass.states.get("input_text.universal_remote_input_ms").state)
            await self.scripts["remote_modes_prepare"].async_run({"button": "input", "received_ms": stamp + 1000}, context=Context())
            self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, pair)
            self.assertEqual(self.hass.states.get("input_boolean.universal_remote_native_target").state, "on")
            await asyncio.sleep(1.1)
            self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, pair)
            self.assertEqual(self.appliance_calls(), [])

    async def test_following_command_flushes_pending_input_without_later_switch(self):
        self.reset()
        await self.scripts["remote_modes_prepare"].async_run({"button": "input"}, context=Context())
        await self.run_automation("universal_remote_dispatcher", "up")
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "projector")
        self.assertEqual(self.appliance_calls(), [("kodi.call_method", {"entity_id": "media_player.home", "method": "Input.Up"})])
        await asyncio.sleep(1.1)
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "projector")

    async def test_projector_expiry_returns_tv_and_does_not_power_anything(self):
        self.reset(("projector", "off", "on"))
        self.hass.states.async_set("input_text.universal_remote_projector_until_ms", "1")
        self.hass.states.async_set("timer.universal_remote_projector", "idle")
        await self.scripts["remote_modes_prepare"].async_run({"button": "projector_timeout"}, context=Context())
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "tv")
        self.assertEqual(self.hass.states.get("input_boolean.universal_remote_native_target").state, "off")
        self.assertEqual(self.appliance_calls(), [])

    async def test_stale_projector_timer_does_not_exit_refreshed_mode(self):
        self.reset(("projector", "off", "on"))
        await self.scripts["remote_modes_prepare"].async_run({"button": "projector_timeout"}, context=Context())
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "projector")

    async def test_only_projector_commands_extend_inactivity(self):
        for button, audio, extends in [
            ("up","off",True), ("volume_up","off",True), ("power","on",True),
            ("smart","off",False), ("prime","off",False), ("channel_up","off",False),
            ("volume_up","on",False), ("audio","off",False),
        ]:
            with self.subTest(button=button, audio=audio):
                self.reset(("projector", audio, "off"))
                await self.scripts["remote_modes_prepare"].async_run({"button": button}, context=Context())
                timers = [x for x in self.calls if x[0] == "timer.start"]
                self.assertEqual(bool(timers), extends)

    async def test_navigation_uses_four_exact_targets_and_kodi_ok(self):
        for pair, native, direction, action, target, command in [
            ("tv",False,"ok","remote.send_command","remote.televizor","KEYCODE_DPAD_CENTER"),
            ("tv",True,"ok","remote.send_command","remote.ue48j5500_ue48j5500","KEY_ENTER"),
            ("projector",False,"ok","kodi.call_method","media_player.home","Input.Select"),
            ("projector",True,"ok","button.press","button.projector_ok",None),
        ]:
            with self.subTest(pair=pair,native=native):
                self.reset()
                await self.scripts["remote_nav"].async_run({"direction":direction,"pair":pair,"native":native},context=Context())
                calls=self.appliance_calls()
                self.assertEqual(len(calls),1)
                self.assertEqual(calls[0][0],action)
                self.assertIn(target, calls[0][1]["entity_id"])
                if command is not None:
                    self.assertEqual(calls[0][1].get("command",calls[0][1].get("method")),command)

    async def test_cc_exit_always_opens_home_and_back_remains_back(self):
        self.reset()
        self.set_power_pair("on", "off")
        await self.run_automation("universal_remote_dispatcher", "exit")
        await self.run_automation("universal_remote_dispatcher", "back")
        self.assertEqual(self.appliance_calls(), [
            ("remote.send_command", {"entity_id": ["remote.televizor"],
                                     "command": "KEYCODE_HOME", "delay_secs": 0}),
            ("remote.send_command", {"entity_id": ["remote.televizor"],
                                     "command": "KEYCODE_BACK", "delay_secs": 0}),
        ])

    async def test_rapid_navigation_volume_and_delete_are_not_dropped_or_debounced(self):
        for button, service, command in [
            ("up", "remote.send_command", "KEYCODE_DPAD_UP"),
            ("volume_up", "media_player.volume_up", None),
            ("dash", "androidtv_remote.edit_text", "delete_backward"),
        ]:
            with self.subTest(button=button):
                self.reset()
                self.set_power_pair("on", "off")
                # Real HA Script queues and templates, with only external device
                # services replaced. A one-second/key delay cannot fit this bound.
                await asyncio.wait_for(asyncio.gather(*(
                    self.run_automation("universal_remote_dispatcher", button)
                    for _ in range(12)
                )), 2.0)
                calls = self.appliance_calls()
                self.assertEqual(len(calls), 12)
                self.assertTrue(all(name == service for name, _ in calls))
                expected_target = TV if command is None else "remote.televizor"
                self.assertTrue(all(data["entity_id"] == [expected_target] for _, data in calls))
                if service == "androidtv_remote.edit_text":
                    self.assertTrue(all(data["operation"] == command and data["text"] == "" for _, data in calls))
                elif command:
                    self.assertTrue(all(data["command"] == command for _, data in calls))
                    self.assertTrue(all(data["delay_secs"] == 0 for _, data in calls))

    async def test_input_after_double_window_is_two_singles_not_native_toggle(self):
        self.reset()
        await self.scripts["remote_modes_prepare"].async_run({"button": "input"}, context=Context())
        stamp = int(self.hass.states.get("input_text.universal_remote_input_ms").state)
        await self.scripts["remote_modes_prepare"].async_run({"button": "input", "received_ms": stamp + 1001}, context=Context())
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "projector")
        self.assertEqual(self.hass.states.get("input_boolean.universal_remote_native_target").state, "off")
        # Flush the second single with an immediate next command.
        await self.scripts["remote_modes_prepare"].async_run({"button": "right"}, context=Context())
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "tv")
        self.assertEqual(self.appliance_calls(), [])

    async def test_audio_double_tap_has_no_single_play_side_effect_and_needs_no_hold(self):
        self.reset()
        first = asyncio.create_task(self.scripts["audio_mode_handle_press"].async_run({}, context=Context()))
        await asyncio.sleep(0.05)
        await self.scripts["audio_mode_handle_press"].async_run({}, context=Context())
        await first
        self.assertEqual(self.hass.states.get("input_boolean.audio_mode").state, "on")
        self.assertFalse(any(data.get("command") == "play_pause" for action,data in self.calls
                             if action == "script.music_remote_command"))
        await self.scripts["audio_mode_handle_press"].async_run({}, context=Context())
        self.assertEqual(self.hass.states.get("input_boolean.audio_mode").state, "off")

    async def test_input_single_at_projector_expiry_does_not_reenter_projector(self):
        self.reset(("projector", "off", "on"))
        await self.scripts["remote_modes_prepare"].async_run({"button": "input"}, context=Context())
        self.hass.states.async_set("input_text.universal_remote_projector_until_ms", "1")
        await self.scripts["remote_modes_prepare"].async_run({"button": "projector_timeout"}, context=Context())
        await asyncio.sleep(1.1)
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "tv")
        self.assertEqual(self.hass.states.get("input_boolean.universal_remote_native_target").state, "off")
        self.assertEqual(self.appliance_calls(), [])

    async def test_double_input_at_expiry_keeps_first_pair_and_toggles_first_target(self):
        self.reset(("projector", "off", "off"))
        await self.scripts["remote_modes_prepare"].async_run({"button": "input"}, context=Context())
        stamp = int(self.hass.states.get("input_text.universal_remote_input_ms").state)
        self.hass.states.async_set("input_text.universal_remote_projector_until_ms", "1")
        await self.scripts["remote_modes_prepare"].async_run({"button": "projector_timeout"}, context=Context())
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "tv")
        await self.scripts["remote_modes_prepare"].async_run({"button": "input", "received_ms":stamp+500}, context=Context())
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "projector")
        self.assertEqual(self.hass.states.get("input_boolean.universal_remote_native_target").state, "on")
        self.assertEqual(self.appliance_calls(), [])

    async def test_unknown_player_mute_does_not_guess_and_native_tv_uses_toggle(self):
        for pair in ("tv","projector"):
            self.reset((pair,"off","off"))
            await self.scripts["remote_volume"].async_run({"command":"mute","pair":pair,"native":False},context=Context())
            self.assertEqual(self.appliance_calls(), [])
        await self.scripts["remote_volume"].async_run({"command":"mute","pair":"tv","native":True},context=Context())
        self.assertEqual(self.appliance_calls(), [
            ("remote.send_command",{"entity_id":["remote.ue48j5500_ue48j5500"],"command":"KEY_MUTE","delay_secs":0})
        ])

    async def test_native_target_backspace_does_not_leak_to_player(self):
        for pair in ("tv","projector"):
            self.reset((pair,"off","on"))
            await self.scripts["t9_backspace"].async_run({"pair":pair,"native":True},context=Context())
            self.assertEqual(self.appliance_calls(), [])

    async def test_legacy_launch_and_tv_transport_use_fixed_pairs_without_hdmi_switching(self):
        legacy = yaml.safe_load((PACKAGE.parents[1] / "scripts.yaml").read_text())
        for source, name in product(
            ("chromecast", "pc", "projector"),
            ("vkliuchi_serialy", "vkliuchi_hromkast", "tv_pause", "tv_play"),
        ):
            with self.subTest(source=source, name=name):
                self.reset(("projector", "off", "on"))
                self.hass.states.async_set("input_text.tv_source", source)
                config = legacy[name]
                script = Script(self.hass, cv.SCRIPT_SCHEMA(config["sequence"]), name, "script")
                await script.async_run({}, context=Context())
                action = {"tv_pause":"media_pause", "tv_play":"media_play"}.get(name,"turn_on")
                target = "media_player.projector" if name == "vkliuchi_serialy" else TV
                self.assertEqual(self.appliance_calls(), [("media_player."+action, {"entity_id":[target]})])
                self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "projector")
                self.assertEqual(self.hass.states.get("input_text.tv_source").state, source)

    async def test_legacy_music_switches_target_living_room_station_and_named_sources(self):
        legacy = yaml.safe_load((PACKAGE.parents[1] / "scripts.yaml").read_text())
        for name, source in [("igraj_na_teleke","Телевизор"),("igraj_na_kolonke","Станция")]:
            self.reset()
            config = legacy[name]
            script = Script(self.hass, cv.SCRIPT_SCHEMA(config["sequence"]), name, "script")
            await script.async_run({}, context=Context())
            self.assertEqual(self.appliance_calls(), [
                ("media_player.select_source", {
                    "entity_id":["media_player.yandex_station_m0011hm00z86hg"], "source":source,
                }),
            ])

    async def test_t9_cycles_are_serialized_text_edit_not_back_navigation(self):
        self.reset()
        await self.scripts["t9_send_char"].async_run({"char":"b","mode":"cycle","pair":"tv","native":False},context=Context())
        self.assertEqual(self.appliance_calls(), [
            ("androidtv_remote.edit_text", {"entity_id": ["remote.televizor"],
                                            "operation": "replace_previous", "text": "b"}),
        ])

    async def test_explicit_audio_mode_keeps_music_ownership_during_av_playback(self):
        self.reset(("tv", "on", "off"))
        self.hass.states.async_set(TV, "playing")
        await self.run_automation("universal_remote_dispatcher", "play")
        commands = [data for action, data in self.calls if action == "script.music_remote_command"
                    and data.get("command") not in {"beep_on", "beep_off"}]
        self.assertEqual(commands, [{"command": "play_pause"}])
        self.assertEqual([x for x in self.calls if x[0].startswith("media_player.")], [])

    async def test_reconnected_receiver_does_not_replay_recent_cached_button(self):
        now = dt_util.utcnow()
        for identity, button in [
            ("universal_remote_dispatcher", "smart"), ("universal_remote_prime", "prime"),
            ("universal_remote_disney", "disney"),
        ]:
            with self.subTest(automation=identity):
                self.reset()
                old = State("event.ekf_universal_remote", "unavailable",
                            last_updated=now - timedelta(milliseconds=500))
                current = State(old.entity_id, (now - timedelta(seconds=1)).isoformat(), {
                    "event_type": button, "last_received": now.timestamp() - 1,
                    "receiver_enabled": True,
                })
                await self.run_automation(identity, button, trigger_override={
                    "platform": "state", "entity_id": old.entity_id,
                    "from_state": old, "to_state": current,
                })
                self.assertEqual(self.calls, [])

    def set_power_pair(self, tv, projector, **projector_attributes):
        self.hass.states.async_set(
            TV, tv, {"power_intent_revision": "tv:0", "last_power_intent": None,
                     "power_sync_target": None}
        )
        self.hass.states.async_set(
            "media_player.projector", projector,
            {"power_intent_revision": "projector:0", "last_power_intent": None,
             "power_sync_target": None, **projector_attributes}
        )

    def clear_explicit_focus(self):
        self.hass.states.async_set("input_text.universal_remote_projector_until_ms", "0")
        self.hass.states.async_set("input_text.universal_remote_focus_seconds", "60")
        self.hass.states.async_set("input_text.universal_remote_wake_context", "{}")

    async def prepare_mode(self, button, **data):
        result = await self.scripts["remote_modes_prepare"].async_run(
            {"button": button, **data}, context=Context()
        )
        return result.service_response

    async def test_only_powered_projector_is_automatic_pair(self):
        for state in ("on", "playing", "paused", "idle", "buffering"):
            with self.subTest(projector=state):
                self.reset()
                self.clear_explicit_focus()
                self.set_power_pair("off", state)
                await self.run_automation("universal_remote_dispatcher", "up")
                self.assertEqual(self.appliance_calls(), [
                    ("kodi.call_method", {"entity_id": "media_player.home", "method": "Input.Up"})
                ])
                self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "projector")
                self.assertEqual(self.hass.states.get("input_text.universal_remote_projector_until_ms").state, "0")

    async def test_automatic_focus_defaults_tv_when_tv_both_or_neither_are_on(self):
        for tv, projector in [("on", "off"), ("playing", "on"), ("off", "off"),
                              ("unknown", "unavailable")]:
            with self.subTest(tv=tv, projector=projector):
                self.reset(("projector", "off", "on"))
                self.clear_explicit_focus()
                self.set_power_pair(tv, projector)
                route = await self.prepare_mode("power_state")
                self.assertEqual(route, {"pair": "tv", "native": False})
                self.assertEqual(self.appliance_calls(), [])

    async def test_expired_focus_follows_current_power_state_without_power_action(self):
        for tv, projector, expected in [("off", "on", "projector"), ("on", "off", "tv"),
                                         ("on", "on", "tv"), ("off", "off", "tv")]:
            with self.subTest(tv=tv, projector=projector):
                self.reset(("projector", "off", "on"))
                self.set_power_pair(tv, projector)
                self.hass.states.async_set("input_text.universal_remote_projector_until_ms", "1")
                self.assertEqual(await self.prepare_mode("projector_timeout"),
                                 {"pair": expected, "native": False})
                self.assertEqual(self.appliance_calls(), [])

    async def test_input_wakes_only_other_off_pair_without_blocking_navigation(self):
        for original, destination in [("tv", "projector"), ("projector", "tv")]:
            with self.subTest(original=original):
                self.reset()
                self.clear_explicit_focus()
                self.set_power_pair("on" if original == "tv" else "off",
                                    "on" if original == "projector" else "off")
                entered, release = asyncio.Event(), asyncio.Event()
                target = TV if destination == "tv" else "media_player.projector"

                async def slow_wake(call):
                    self.calls.append(("ekf_appliances.wake_if_current", dict(call.data)))
                    entered.set()
                    await release.wait()
                    self.hass.states.async_set(target, "on", {"power_sync_target": None})

                self.hass.services.async_register("ekf_appliances", "wake_if_current", slow_wake)
                try:
                    await self.prepare_mode("input")
                    await asyncio.wait_for(
                        self.run_automation("universal_remote_dispatcher", "up"), 0.3
                    )
                    await asyncio.wait_for(entered.wait(), 0.3)
                    self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, destination)
                    self.assertEqual(self.hass.states.get("input_text.universal_remote_focus_seconds").state, "300")
                    # A state event before the power service has published its own
                    # intent must not bounce the focus back to the already-on pair.
                    self.assertEqual((await self.prepare_mode("power_state"))["pair"], destination)
                    await asyncio.wait_for(
                        self.run_automation("universal_remote_dispatcher", "down"), 0.3
                    )
                    power = [x for x in self.appliance_calls() if x[0] == "ekf_appliances.wake_if_current"]
                    self.assertEqual(power, [("ekf_appliances.wake_if_current", {"entity_id": [target], "expected_revision": destination + ":0"})])
                    nav = [x for x in self.appliance_calls() if x[0] != "ekf_appliances.wake_if_current"]
                    if destination == "projector":
                        self.assertEqual([x[1]["method"] for x in nav], ["Input.Up", "Input.Down"])
                    else:
                        self.assertEqual([x[1]["command"] for x in nav], ["KEYCODE_DPAD_UP", "KEYCODE_DPAD_DOWN"])
                finally:
                    release.set()
                    tasks = self.background_by_script.get("remote_pair_wake", [])
                    if tasks:
                        await asyncio.wait_for(asyncio.gather(*tasks), 0.5)
                self.assertEqual(self.hass.states.get("input_text.universal_remote_wake_context").state, "{}")
                self.assertEqual((await self.prepare_mode("power_state"))["pair"], destination)

    async def test_both_off_both_on_and_unknown_destinations_do_not_wake(self):
        for tv, projector, expected in [
            ("off", "off", "projector"), ("on", "on", "projector"),
            ("on", "unknown", "projector"), ("unknown", "on", "tv"),
            ("unknown", "off", "projector"), ("on", "unavailable", "projector"),
        ]:
            with self.subTest(tv=tv, projector=projector):
                self.reset()
                self.clear_explicit_focus()
                self.set_power_pair(tv, projector)
                await self.prepare_mode("input")
                route = await self.prepare_mode("up")
                self.assertEqual(route, {"pair": expected, "native": False})
                self.assertEqual(self.appliance_calls(), [])
                self.assertEqual(self.hass.states.get("input_text.universal_remote_focus_seconds").state, "60")

    async def test_only_projector_on_double_input_changes_target_without_waking_tv(self):
        self.reset()
        self.clear_explicit_focus()
        self.set_power_pair("off", "on")
        await self.prepare_mode("input")
        stamp = int(self.hass.states.get("input_text.universal_remote_input_ms").state)
        self.assertEqual(await self.prepare_mode("input", received_ms=stamp + 1000),
                         {"pair": "projector", "native": True})
        self.assertEqual(self.appliance_calls(), [])
        await asyncio.sleep(1.1)
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "projector")
        self.assertEqual(self.appliance_calls(), [])

    async def test_off_focus_follows_remaining_on_pair_but_pending_boot_keeps_focus(self):
        self.reset(("projector", "off", "on"))
        self.set_power_pair("on", "off")
        self.assertEqual(await self.prepare_mode("power_state"), {"pair": "tv", "native": False})
        self.reset(("projector", "off", "off"))
        self.set_power_pair("on", "off", power_sync_target=True)
        self.hass.states.async_set("input_text.universal_remote_projector_until_ms", "1")
        self.assertEqual((await self.prepare_mode("power_state"))["pair"], "projector")
        self.hass.states.async_set("media_player.projector", "off", {
            "power_sync_target": None, "power_sync_error": "Boot failed",
        })
        self.assertEqual(await self.prepare_mode("power_state"), {"pair": "tv", "native": False})
        self.assertEqual(self.appliance_calls(), [])

    async def test_long_focus_refreshes_for_av_only_in_either_pair(self):
        for pair, button, audio, refresh in [
            ("tv", "up", "off", True), ("projector", "volume_up", "off", True),
            ("tv", "power", "on", True), ("projector", "smart", "off", False),
            ("tv", "channel_up", "off", False), ("projector", "prime", "off", False),
            ("tv", "volume_up", "on", False),
        ]:
            with self.subTest(pair=pair, button=button, audio=audio):
                self.reset((pair, audio, "off"))
                self.set_power_pair("on", "on")
                self.hass.states.async_set("input_text.universal_remote_focus_seconds", "300")
                deadline = int(dt_util.utcnow().timestamp() * 1000) + 12345
                self.hass.states.async_set("input_text.universal_remote_projector_until_ms", str(deadline))
                await self.prepare_mode(button)
                actual = int(self.hass.states.get("input_text.universal_remote_projector_until_ms").state)
                if refresh:
                    self.assertGreater(actual, int(dt_util.utcnow().timestamp() * 1000) + 299000)
                else:
                    self.assertEqual(actual, deadline)

    async def test_old_wake_completion_does_not_clear_a_newer_intent(self):
        self.reset()
        self.set_power_pair("off", "on")
        future = int(dt_util.utcnow().timestamp() * 1000) + 300000
        context = json.dumps({"pair": "tv", "id": "new", "until_ms": future, "power_intent_revision": "tv:0"})
        self.hass.states.async_set("input_text.universal_remote_wake_context", context)
        self.hass.states.async_set("input_text.universal_remote_projector_until_ms", str(future))
        self.hass.states.async_set("input_text.universal_remote_focus_seconds", "300")
        self.assertEqual((await self.prepare_mode("wake_done", wake_id="old"))["pair"], "tv")
        self.assertEqual(self.hass.states.get("input_text.universal_remote_wake_context").state, context)
        self.assertEqual((await self.prepare_mode("wake_done", wake_id="new"))["pair"], "projector")
        self.assertEqual(self.hass.states.get("input_text.universal_remote_wake_context").state, "{}")
        self.assertEqual(self.appliance_calls(), [])

    async def test_pending_power_does_not_block_smart_ac_or_input(self):
        self.reset()
        self.set_power_pair("on", "on")
        entered, release = asyncio.Event(), asyncio.Event()

        async def pending_power(call):
            self.calls.append(("media_player.toggle", dict(call.data)))
            entered.set()
            await release.wait()

        self.hass.services.async_register("media_player", "toggle", pending_power)
        power = asyncio.create_task(self.run_automation("universal_remote_dispatcher", "power"))
        try:
            await asyncio.wait_for(entered.wait(), 0.3)
            for button in ("smart", "channel_up", "input", "up"):
                await asyncio.wait_for(
                    self.run_automation("universal_remote_dispatcher", button), 0.3
                )
            self.assertFalse(power.done())
            calls = self.appliance_calls()
            self.assertIn(("light.toggle", {"entity_id": [GLOBUS]}), calls)
            self.assertIn(("climate.set_temperature", {"entity_id": [AC], "temperature": 25}), calls)
            self.assertIn(("kodi.call_method", {"entity_id": "media_player.home", "method": "Input.Up"}), calls)
            self.assertEqual([x for x in calls if x[0].startswith("media_player.")],
                             [("media_player.toggle", {"entity_id": [TV]})])
        finally:
            release.set()
            await asyncio.wait_for(power, 0.5)

    async def test_wake_failure_clears_intent_and_follows_remaining_pair(self):
        self.reset()
        self.clear_explicit_focus()
        self.set_power_pair("on", "off")

        async def failed_wake(call):
            self.calls.append(("ekf_appliances.wake_if_current", dict(call.data)))
            raise HomeAssistantError("Confirmed pair boot failure")

        self.hass.services.async_register("ekf_appliances", "wake_if_current", failed_wake)
        await self.prepare_mode("input")
        await self.prepare_mode("up")
        await asyncio.wait_for(
            asyncio.gather(*self.background_by_script.get("remote_pair_wake", [])), 0.5
        )
        self.assertEqual(self.hass.states.get("input_text.universal_remote_wake_context").state, "{}")
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "tv")
        self.assertEqual(self.appliance_calls(), [
            ("ekf_appliances.wake_if_current", {"entity_id": ["media_player.projector"], "expected_revision": "projector:0"})
        ])

    async def test_input_into_pending_boot_does_not_send_another_wake(self):
        self.reset()
        self.clear_explicit_focus()
        self.set_power_pair("on", "off", power_sync_target=True)
        await self.prepare_mode("input")
        self.assertEqual(await self.prepare_mode("up"), {"pair": "projector", "native": False})
        self.assertEqual(self.hass.states.get("input_text.universal_remote_focus_seconds").state, "300")
        self.assertEqual(self.appliance_calls(), [])

    async def test_expired_wake_task_cannot_send_a_delayed_power_command(self):
        self.reset(("projector", "off", "off"))
        self.set_power_pair("on", "off")
        self.hass.states.async_set("input_text.universal_remote_wake_context",
                                   json.dumps({"pair": "projector", "id": "expired", "until_ms": 1}))
        await self.scripts["remote_pair_wake"].async_run(
            {"pair": "projector", "wake_id": "expired"}, context=Context()
        )
        self.assertEqual(await self.prepare_mode("power_state"), {"pair": "tv", "native": False})
        self.assertEqual(self.appliance_calls(), [])

    async def test_new_off_intent_invalidates_an_older_input_wake(self):
        self.reset(("projector", "off", "off"))
        self.set_power_pair("on", "off", power_sync_target=True)
        requested_us = int(dt_util.utcnow().timestamp() * 1000000)
        future = int(dt_util.utcnow().timestamp() * 1000) + 300000
        self.hass.states.async_set(
            "input_text.universal_remote_wake_context",
            json.dumps({"pair": "projector", "id": requested_us, "until_ms": future, "power_intent_revision": "projector:0"}),
        )
        self.hass.states.async_set("input_text.universal_remote_projector_until_ms", str(future))
        # A newer canonical OFF supersedes the earlier INPUT wake, even if the
        # cancelled wake task never reaches its normal wake_done callback.
        self.hass.states.async_set(
            "media_player.projector", "off", {"power_sync_target": False,
                                            "last_power_intent": False,
                                            "power_intent_revision": "projector:1"}
        )
        self.assertEqual(await self.prepare_mode("power_state"), {"pair": "tv", "native": False})
        self.assertEqual(self.hass.states.get("input_text.universal_remote_wake_context").state, "{}")
        await self.scripts["remote_pair_wake"].async_run(
            {"pair": "projector", "wake_id": requested_us}, context=Context()
        )
        self.assertEqual(self.appliance_calls(), [])

    async def test_new_off_intent_blocks_wake_before_state_automation_runs(self):
        self.reset(("projector", "off", "off"))
        self.set_power_pair("on", "off", power_sync_target=True)
        requested_us = int(dt_util.utcnow().timestamp() * 1000000)
        self.hass.states.async_set(
            "input_text.universal_remote_wake_context",
            json.dumps({"pair": "projector", "id": requested_us,
                        "power_intent_revision": "projector:0", "until_ms": int(dt_util.utcnow().timestamp() * 1000) + 300000}),
        )
        self.hass.states.async_set(
            "media_player.projector", "off", {"power_sync_target": False,
                                            "last_power_intent": False,
                                            "power_intent_revision": "projector:1"}
        )
        # The background worker may run before the queued power_state handler.
        await self.scripts["remote_pair_wake"].async_run(
            {"pair": "projector", "wake_id": requested_us}, context=Context()
        )
        self.assertEqual(self.appliance_calls(), [])

    async def test_new_input_can_reverse_an_older_pending_shutdown(self):
        self.reset()
        self.clear_explicit_focus()
        self.set_power_pair("on", "off", power_sync_target=False)
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_publish(call):
            self.calls.append(("ekf_appliances.wake_if_current", dict(call.data)))
            entered.set()
            await release.wait()
            self.hass.states.async_set("media_player.projector", "on", {"power_sync_target": None})

        self.hass.services.async_register("ekf_appliances", "wake_if_current", delayed_publish)
        try:
            await self.prepare_mode("input")
            self.assertEqual(await self.prepare_mode("up"), {"pair": "projector", "native": False})
            await asyncio.wait_for(entered.wait(), 0.5)
            # The OFF attribute predates this INPUT. It must not cancel the new
            # explicit request before the slow service publishes its ON intent.
            self.assertEqual(await self.prepare_mode("power_state"), {"pair": "projector", "native": False})
            self.assertEqual(self.hass.states.get("input_text.universal_remote_focus_seconds").state, "300")
        finally:
            release.set()
            tasks = self.background_by_script.get("remote_pair_wake", [])
            if tasks:
                await asyncio.wait_for(asyncio.gather(*tasks), 0.5)
        self.assertEqual(self.appliance_calls(), [
            ("ekf_appliances.wake_if_current", {"entity_id": ["media_player.projector"], "expected_revision": "projector:0"}),
        ])

    async def test_metadata_update_does_not_cancel_input_reversing_an_old_off(self):
        self.reset()
        self.clear_explicit_focus()
        old_intent = {"power_sync_target": False, "last_power_intent": False,
                      "power_intent_revision": "incarnation:1"}
        self.set_power_pair("on", "off", **old_intent)
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_publish(call):
            self.calls.append((f"{call.domain}.{call.service}", dict(call.data)))
            entered.set()
            await release.wait()
            self.hass.states.async_set("media_player.projector", "on")

        self.hass.services.async_register("ekf_appliances", "wake_if_current", delayed_publish)
        try:
            await self.prepare_mode("input")
            await self.prepare_mode("up")
            await asyncio.wait_for(entered.wait(), 0.5)
            # last_updated changes for volume, but the power intent is unchanged.
            self.hass.states.async_set(
                "media_player.projector", "off", {**old_intent, "volume_level": 0.4}
            )
            self.assertEqual(await self.prepare_mode("power_state"),
                             {"pair": "projector", "native": False})
            self.assertNotEqual(
                self.hass.states.get("input_text.universal_remote_wake_context").state, "{}"
            )
        finally:
            release.set()
            tasks = self.background_by_script.get("remote_pair_wake", [])
            if tasks:
                await asyncio.wait_for(asyncio.gather(*tasks), 0.5)

    async def test_off_after_first_input_cannot_be_overridden_when_double_window_expires(self):
        self.reset()
        self.clear_explicit_focus()
        self.set_power_pair("on", "off", power_sync_target=None, last_power_intent=False,
                            power_intent_revision="incarnation:1")
        await self.prepare_mode("input")
        # Explicit OFF arrives after the physical INPUT, but before its delayed
        # single-click decision. It completes while the display is already off.
        self.hass.states.async_set(
            "media_player.projector", "off",
            {"power_sync_target": None, "last_power_intent": False,
             "power_intent_revision": "incarnation:2"},
        )
        await asyncio.sleep(1.1)
        self.assertEqual(self.appliance_calls(), [])
        self.assertEqual(self.hass.states.get("input_select.universal_remote_pair").state, "tv")
        self.assertEqual(self.hass.states.get("input_text.universal_remote_input_ms").state, "0")
        # A physically newer INPUT after that OFF is a fresh, valid wake request.
        await self.prepare_mode("input")
        await self.prepare_mode("up")
        await self.hass.async_block_till_done()
        self.assertEqual(self.appliance_calls(), [
            ("ekf_appliances.wake_if_current",
             {"entity_id": ["media_player.projector"], "expected_revision": "incarnation:2"}),
        ])

    async def test_completed_new_off_still_cancels_a_queued_input_wake(self):
        self.reset(("projector", "off", "off"))
        future = int(dt_util.utcnow().timestamp() * 1000) + 300000
        wake_id = int(dt_util.utcnow().timestamp() * 1000000)
        self.hass.states.async_set(
            "input_text.universal_remote_wake_context",
            json.dumps({"pair": "projector", "id": wake_id, "until_ms": future,
                        "power_intent_revision": "incarnation:1"}),
        )
        self.hass.states.async_set("input_text.universal_remote_projector_until_ms", str(future))
        # The newer OFF already completed before either queued callback runs.
        self.set_power_pair("on", "off", power_sync_target=None, last_power_intent=False,
                            power_intent_revision="incarnation:3")
        await self.scripts["remote_pair_wake"].async_run(
            {"pair": "projector", "wake_id": wake_id}, context=Context()
        )
        self.assertEqual(self.appliance_calls(), [])
        self.assertEqual(await self.prepare_mode("power_state"), {"pair": "tv", "native": False})
        self.assertEqual(self.hass.states.get("input_text.universal_remote_wake_context").state, "{}")

    async def test_reloaded_power_pair_rejects_a_wake_from_its_previous_incarnation(self):
        self.reset(("projector", "off", "off"))
        wake_id = int(dt_util.utcnow().timestamp() * 1000000)
        self.hass.states.async_set(
            "input_text.universal_remote_wake_context",
            json.dumps({"pair": "projector", "id": wake_id,
                        "until_ms": int(dt_util.utcnow().timestamp() * 1000) + 300000,
                        "power_intent_revision": "old-instance:0"}),
        )
        self.set_power_pair("on", "off", power_sync_target=None, last_power_intent=None,
                            power_intent_revision="new-instance:0")
        await self.scripts["remote_pair_wake"].async_run(
            {"pair": "projector", "wake_id": wake_id}, context=Context()
        )
        self.assertEqual(self.appliance_calls(), [])
        self.assertEqual(await self.prepare_mode("power_state"), {"pair": "tv", "native": False})

    async def test_non_mapping_helper_values_do_not_disable_global_buttons(self):
        for corrupt in ("null", "[]", "true", "1", '"text"'):
            with self.subTest(helper_value=corrupt):
                self.reset()
                self.hass.states.async_set("input_text.universal_remote_wake_context", corrupt)
                self.hass.states.async_set("input_text.universal_remote_input_context", corrupt)
                await self.run_automation("universal_remote_dispatcher", "smart")
                self.assertEqual(self.appliance_calls(), [
                    ("light.toggle", {"entity_id": [GLOBUS]}),
                ])

    async def test_repeated_double_input_restores_player_target_without_power(self):
        for pair in ("tv", "projector"):
            with self.subTest(pair=pair):
                self.reset((pair, "off", "off"))
                self.set_power_pair("on", "on")
                first = int(dt_util.utcnow().timestamp() * 1000)
                for delta in (0, 400, 1500, 1700):
                    await self.prepare_mode("input", received_ms=first + delta)
                self.assertEqual(
                    self.hass.states.get("input_select.universal_remote_pair").state, pair
                )
                self.assertEqual(
                    self.hass.states.get("input_boolean.universal_remote_native_target").state, "off"
                )
                self.assertEqual(self.appliance_calls(), [])


if __name__ == "__main__":
    unittest.main()
