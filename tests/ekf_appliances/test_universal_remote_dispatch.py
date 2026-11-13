"""Execute the living-room remote package against real HA script/template helpers."""
import asyncio
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
import tempfile
import unittest

import yaml
from homeassistant import loader
from homeassistant.core import Context, HomeAssistant, State, SupportsResponse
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
        actions = {
            "media_player.turn_on", "media_player.turn_off", "media_player.toggle", "media_player.select_source",
            "media_player.media_pause", "media_player.media_play", "media_player.media_play_pause",
            "media_player.media_previous_track", "media_player.media_next_track",
            "media_player.volume_up", "media_player.volume_down",
            "media_player.volume_set", "media_player.volume_mute",
            "remote.turn_on", "remote.turn_off", "remote.send_command",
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
        async def start_script(call):
            for entity in call.data.get("entity_id", []):
                name = entity.split(".", 1)[1]
                variables = call.data.get("variables", {})
                # Exact ScriptEntity._async_start_run(wait=False) behavior.
                script_stack_cv.set([])
                task = self.hass.async_create_task(self.scripts[name].async_run(variables, context=call.context))
                self.background.append(task)
        self.hass.services.async_register("script", "turn_on", start_script)
        self.reset()

    async def asyncTearDown(self):
        for script in self.scripts.values():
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
            ("input_text.universal_remote_projector_until_ms", str(int(dt_util.utcnow().timestamp()*1000)+60000)),
            ("timer.universal_remote_projector", "active" if source == "projector" else "idle"),
            ("input_boolean.nav_to_tv", navigation), ("input_boolean.projector_power", "off"),
            ("input_boolean.audio_was_playing", "off"), ("input_text.audio_last_press_ms", "0"),
            ("input_text.ac_last_mode", "cool"), (TV, "off"),
            ("media_player.projector", "off"), ("media_player.televizor", "off"),
            (GLOBUS, "off"),
        ):
            self.hass.states.async_set(entity, state)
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
        script = Script(self.hass, cv.SCRIPT_SCHEMA(sequence), identity, "automation")
        await script.async_run({"trigger": trigger, **variables}, context=Context())

    def appliance_calls(self):
        return [item for item in self.calls if item[0].split(".")[0] in
                {"climate", "light", "media_player", "remote", "button", "kodi"} or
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
            ("samsung_ir_passback_source_sync", "samsung_ir_source"),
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
            ("samsung_ir_passback_source_sync", "samsung_ir_source"),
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
            ("remote.send_command",{"entity_id":["remote.televizor"],"command":"KEYCODE_DEL","delay_secs":0}),
            ("remote.send_command",{"entity_id":["remote.televizor"],"command":"text:b","delay_secs":0}),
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
            ("samsung_ir_passback_source_sync", "samsung_ir_source"),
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


if __name__ == "__main__":
    unittest.main()
