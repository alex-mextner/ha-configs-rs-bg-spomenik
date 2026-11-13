"""Execute the living-room remote package against real HA script/template helpers."""
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
import tempfile
import unittest

import yaml
from homeassistant import loader
from homeassistant.core import Context, HomeAssistant, State
from homeassistant.helpers import config_validation as cv, frame, trigger
from homeassistant.helpers.script import Script
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util

PACKAGE = Path(__file__).resolve().parents[2] / "packages/universal_remote.yaml"
MODES = list(product(("chromecast", "pc", "projector"), ("off", "on"), ("off", "on")))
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
            "media_player.turn_on", "media_player.turn_off", "media_player.toggle",
            "media_player.media_pause", "media_player.media_play_pause",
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
            "script.projector_turn_off",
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
                await script.async_run(dict(call.data), context=call.context)

            self.hass.services.async_register("script", name, run_script)
        self.reset()

    async def asyncTearDown(self):
        for script in self.scripts.values():
            await script.async_stop()
        await self.hass.async_block_till_done()
        self.temp.cleanup()

    def reset(self, mode=("chromecast", "off", "off"), ac_mode="heat", target=24):
        source, audio, navigation = mode
        self.calls.clear()
        for entity, state in (
            ("input_text.tv_source", source), ("input_boolean.audio_mode", audio),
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
                {"climate", "light", "media_player", "remote", "button"} or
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
                self.reset(("chromecast", "on", "off"))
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

    async def test_normal_transport_uses_music_until_selected_av_is_active(self):
        for source, state, button in product(
            ("chromecast", "pc", "projector"),
            ("off", "idle", "on", "playing", "paused", "buffering"),
            ("play", "prev", "next", "volume_up", "volume_down", "mute"),
        ):
            with self.subTest(source=source, state=state, button=button):
                self.reset((source, "off", "off"))
                display = "media_player.projector" if source == "projector" else TV
                self.hass.states.async_set(display, state, {"is_volume_muted": False})
                await self.run_automation("universal_remote_dispatcher", button)
                if state not in ("playing", "paused", "buffering"):
                    command = {"play": "play_pause", "prev": "previous", "next": "next",
                               "volume_up": "volume_up", "volume_down": "volume_down",
                               "mute": "mute_toggle"}[button]
                    wanted = ("script.music_remote_command", {"command": command})
                elif source == "projector" and button in ("volume_up", "volume_down", "mute"):
                    target = {"volume_up": "button.projector_vol_up",
                              "volume_down": "button.projector_vol_down",
                              "mute": "button.projector_mute"}[button]
                    wanted = ("button.press", {"entity_id": [target]})
                else:
                    action = {"play": "media_play_pause", "prev": "media_previous_track",
                              "next": "media_next_track", "volume_up": "volume_up",
                              "volume_down": "volume_down", "mute": "volume_mute"}[button]
                    target = ("media_player.home" if source == "projector" and
                              button in ("prev", "next") else display)
                    data = {"entity_id": [target]}
                    if button == "mute":
                        data["is_volume_muted"] = True
                    wanted = ("media_player." + action, data)
                self.assertEqual(self.appliance_calls(), [wanted])

    async def test_explicit_audio_mode_keeps_music_ownership_during_av_playback(self):
        self.reset(("chromecast", "on", "off"))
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
