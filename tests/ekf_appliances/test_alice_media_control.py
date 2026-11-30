# Copyright (C) 2026 alex-mextner
"""Run Alice voice commands through real HA scripts and EKF routing guards."""

from __future__ import annotations

from copy import deepcopy
from itertools import product
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, patch

import test_universal_remote_runtime as fixture
from homeassistant.components import automation, trace
from homeassistant.components.automation import config as automation_config
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import Context, CoreState, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import restore_state
from homeassistant.helpers.entity import entity_sources
from homeassistant.helpers.script import Script, script_stack_cv
from homeassistant.util.yaml import load_yaml

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "packages/alice_media_control.yaml"
TV = fixture.TV
PROJECTOR = fixture.PROJECTOR
KODI = "media_player.home"
ANDROID_REMOTE = "remote.televizor"
STATION = "media_player.voice_test_station"
FEATURES = 16384 | 1 | 4096 | 16 | 32 | 1024 | 8 | 128 | 256
NAVIGATION = {
    "up": ("KEYCODE_DPAD_UP", "Input.Up"),
    "down": ("KEYCODE_DPAD_DOWN", "Input.Down"),
    "left": ("KEYCODE_DPAD_LEFT", "Input.Left"),
    "right": ("KEYCODE_DPAD_RIGHT", "Input.Right"),
    "ok": ("KEYCODE_DPAD_CENTER", "Input.Select"),
    "back": ("KEYCODE_BACK", "Input.Back"),
    "home": ("KEYCODE_HOME", "GUI.ActivateWindow"),
    "menu": ("KEYCODE_MENU", "Input.ContextMenu"),
    "exit": ("KEYCODE_HOME", "Input.Back"),
    "info": ("KEYCODE_INFO", "Input.Info"),
}


class AliceMediaControlTests(fixture.UniversalRemoteFixture):
    """Only device boundaries are captured; no real remote event is injected."""

    async def asyncSetUp(self) -> None:
        self.assertTrue(PACKAGE.is_file(), "Alice media control package is missing")
        await super().asyncSetUp()
        self.alice = load_yaml(str(PACKAGE))
        config = self.alice["script"]["alice_media_command"]
        self.alice_script = Script(
            self.hass,
            cv.SCRIPT_SCHEMA(config["sequence"]),
            "Alice media command",
            "script",
            script_mode=config["mode"],
            max_runs=config.get("max", 10),
        )
        self.scripts["alice_media_command"] = self.alice_script

        async def run_command(call) -> dict[str, Any] | None:
            if stack := script_stack_cv.get():
                script_stack_cv.set(stack.copy())
            result = await self.alice_script.async_run(dict(call.data), call.context)
            return result.service_response if result else {}

        self.hass.services.async_register(
            "script",
            "alice_media_command",
            run_command,
            supports_response=SupportsResponse.OPTIONAL,
        )
        self.hass.services.async_register("media_player", "media_stop", self.capture)
        self.ready()

    async def asyncTearDown(self) -> None:
        await self.hass.async_stop(force=True)
        await super().asyncTearDown()

    def ready(self, pair="projector", *, speaker=True, native=True) -> None:
        self.reset((pair, "on" if speaker else "off", "on" if native else "off"))
        self.set_power_pair("on", "on")
        for entity in (TV, PROJECTOR, KODI):
            state = self.hass.states.get(entity)
            attributes = dict(state.attributes) if state else {}
            self.hass.states.async_set(
                entity,
                "playing",
                {
                    **attributes,
                    "supported_features": FEATURES,
                    "is_volume_muted": False,
                },
            )
        self.hass.states.async_set(ANDROID_REMOTE, "on", {"supported_features": 4})
        self.controller.refresh()
        self.calls.clear()

    async def command(self, target, command) -> dict[str, Any] | None:
        return await self.hass.services.async_call(
            "script",
            "alice_media_command",
            {"target": target, "command": command},
            blocking=True,
            return_response=True,
            context=Context(),
        )

    async def test_navigation_keeps_named_pair_and_speaker_focus(self) -> None:
        for target, direction in product(("tv", "projector"), NAVIGATION):
            with self.subTest(target=target, direction=direction):
                self.ready(pair="projector" if target == "tv" else "tv")
                before = self.controller.resolve({})
                result = await self.command(target, direction)
                calls = self.appliance_calls()
                self.assertEqual(len(calls), 1)
                action, data = calls[0]
                if target == "tv":
                    self.assertEqual(action, "remote.send_command")
                    self.assertEqual(data["entity_id"], [ANDROID_REMOTE])
                    self.assertEqual(data["command"], NAVIGATION[direction][0])
                else:
                    self.assertEqual(action, "kodi.call_method")
                    self.assertEqual(data["entity_id"], KODI)
                    self.assertEqual(data["method"], NAVIGATION[direction][1])
                    if direction == "home":
                        self.assertEqual(data["window"], "home")
                self.assertEqual(self.controller.resolve({}), before)
                self.assertTrue(result["sent"] is True)

    async def test_off_or_unknown_tv_never_falls_back_to_playing_projector(
        self,
    ) -> None:
        for state in ("off", "unknown", "unavailable"):
            with self.subTest(state=state):
                self.ready()
                self.hass.states.async_set(TV, state, {"supported_features": FEATURES})
                with self.assertRaises(HomeAssistantError):
                    await self.command("tv", "right")
                self.assertEqual(self.appliance_calls(), [])
                self.assertEqual(self.hass.states.get(KODI).state, "playing")

    async def test_unavailable_or_restored_backend_cannot_report_success(self) -> None:
        for target, entity in (("tv", ANDROID_REMOTE), ("projector", KODI)):
            for state, attrs in (
                ("unavailable", {}),
                ("unknown", {}),
                ("off", {}),
                ("on", {"restored": True}),
            ):
                with self.subTest(target=target, state=state, attrs=attrs):
                    self.ready()
                    self.hass.states.async_set(entity, state, attrs)
                    with self.assertRaises(HomeAssistantError):
                        await self.command(target, "ok")
                    self.assertEqual(self.appliance_calls(), [])

    async def test_projector_shutdown_rejects_instead_of_redirecting_to_tv(
        self,
    ) -> None:
        self.ready(pair="tv", speaker=False)
        self.runtime.note_projector_off_requested()
        with self.assertRaises(HomeAssistantError):
            await self.command("projector", "left")
        self.assertEqual(self.appliance_calls(), [])

    async def test_media_and_volume_are_discrete_and_keep_the_requested_owner(
        self,
    ) -> None:
        commands = {
            "play": ("media_play", {}),
            "pause": ("media_pause", {}),
            "play_pause": ("media_play_pause", {}),
            "stop": ("media_stop", {}),
            "previous": ("media_previous_track", {}),
            "next": ("media_next_track", {}),
            "volume_up": ("volume_up", {}),
            "volume_down": ("volume_down", {}),
            "mute": ("volume_mute", {"is_volume_muted": True}),
            "unmute": ("volume_mute", {"is_volume_muted": False}),
        }
        for target, command in product(("tv", "projector"), commands):
            with self.subTest(target=target, command=command):
                self.ready(pair="projector" if target == "tv" else "tv")
                before = self.controller.resolve({})
                result = await self.command(target, command)
                service, parameters = commands[command]
                self.assertEqual(
                    self.appliance_calls(),
                    [
                        (
                            f"media_player.{service}",
                            {
                                "entity_id": [TV if target == "tv" else KODI],
                                **parameters,
                            },
                        )
                    ],
                )
                self.assertEqual(self.controller.resolve({}), before)
                self.assertTrue(result["sent"] is True)

    async def test_volume_guard_matches_actual_backend_requirements(self) -> None:
        for target, command in product(
            ("tv", "projector"), ("volume_up", "volume_down")
        ):
            with self.subTest(target=target, command=command):
                self.ready()
                entity = TV if target == "tv" else KODI
                self.hass.states.async_set(entity, "playing", {"supported_features": 4})
                if target == "tv":
                    with self.assertRaises(HomeAssistantError):
                        await self.command(target, command)
                    self.assertEqual(self.appliance_calls(), [])
                else:
                    result = await self.command(target, command)
                    self.assertEqual(
                        self.appliance_calls(),
                        [(f"media_player.{command}", {"entity_id": [entity]})],
                    )
                    self.assertTrue(result["sent"] is True)

    async def test_unsupported_media_feature_is_not_a_successful_noop(self) -> None:
        for target, command in product(
            ("tv", "projector"), ("pause", "volume_up", "volume_down")
        ):
            with self.subTest(target=target, command=command):
                self.ready()
                entity = TV if target == "tv" else KODI
                self.hass.states.async_set(entity, "playing", {"supported_features": 0})
                with self.assertRaises(HomeAssistantError):
                    await self.command(target, command)
                self.assertEqual(self.appliance_calls(), [])

    async def test_seek_uses_each_players_keys_without_numeric_position_guessing(
        self,
    ) -> None:
        for target, command in product(
            ("tv", "projector"), ("seek_forward", "seek_backward")
        ):
            with self.subTest(target=target, command=command):
                self.ready()
                result = await self.command(target, command)
                calls = self.appliance_calls()
                self.assertEqual(len(calls), 1)
                action, data = calls[0]
                if target == "tv":
                    self.assertEqual(action, "remote.send_command")
                    self.assertEqual(data["entity_id"], [ANDROID_REMOTE])
                    self.assertEqual(
                        data["command"],
                        "KEYCODE_MEDIA_FAST_FORWARD"
                        if command == "seek_forward"
                        else "KEYCODE_MEDIA_REWIND",
                    )
                else:
                    self.assertEqual(action, "kodi.call_method")
                    self.assertEqual(data["entity_id"], KODI)
                    self.assertEqual(data["method"], "Input.ExecuteAction")
                    self.assertEqual(
                        data["action"],
                        "stepforward" if command == "seek_forward" else "stepback",
                    )
                self.assertTrue(result["sent"] is True)

    async def test_power_uses_discrete_paired_entity_and_can_start_from_off(
        self,
    ) -> None:
        for target, command in product(("tv", "projector"), ("turn_on", "turn_off")):
            with self.subTest(target=target, command=command):
                self.ready(pair="projector" if target == "tv" else "tv")
                entity = TV if target == "tv" else PROJECTOR
                state = self.hass.states.get(entity)
                self.hass.states.async_set(
                    entity,
                    "off" if command == "turn_on" else "on",
                    dict(state.attributes),
                )
                if target == "projector":
                    self.assertEqual(
                        self.runtime.projector_power_state, command != "turn_on"
                    )
                result = await self.command(target, command)
                self.assertEqual(
                    self.appliance_calls(),
                    [(f"media_player.{command}", {"entity_id": [entity]})],
                )
                self.assertEqual(
                    self.hass.states.get("input_boolean.audio_mode").state, "on"
                )
                self.assertTrue(result["sent"] is True)

    async def test_invalid_target_or_command_cannot_choose_a_device_or_service(
        self,
    ) -> None:
        for target, command in (
            ("speaker", "up"),
            ("", "ok"),
            ("tv", "toggle"),
            ("tv", "media_player.turn_on"),
            ("projector", ""),
            (["tv"], "up"),
            ("tv", ["up"]),
        ):
            with self.subTest(target=target, command=command):
                self.ready()
                with self.assertRaises(HomeAssistantError):
                    await self.command(target, command)
                self.assertEqual(self.appliance_calls(), [])

    def test_manifest_covers_each_public_command_for_both_named_targets(self) -> None:
        manifest = load_yaml(str(ROOT / "packages/alice_media_commands.json"))
        commands = self.alice["script"]["alice_media_command"]["fields"]["command"][
            "selector"
        ]["select"]["options"]
        self.assertEqual(
            {(item["target"], item["command"]) for item in manifest.values()},
            set(product(("tv", "projector"), commands)),
        )
        self.assertEqual(len(manifest), 2 * len(commands))

    async def test_exact_yandex_marker_routes_once_and_filters_other_events(
        self,
    ) -> None:
        self.hass.config_entries = ConfigEntries(self.hass, {})
        await self.hass.config_entries.async_initialize()
        dr.async_setup(self.hass)
        await dr.async_load(self.hass, load_empty=True)
        await er.async_load(self.hass, load_empty=True)
        await ir.async_load(self.hass, load_empty=True)
        entry = ConfigEntry(
            domain="yandex_station",
            title="Test Station",
            data={},
            options={},
            source="user",
            unique_id="alice-media-test",
            version=1,
            minor_version=1,
            discovery_keys=MappingProxyType({}),
            subentries_data=None,
        )
        with patch.object(
            self.hass.config_entries, "async_setup", new=AsyncMock(return_value=True)
        ):
            await self.hass.config_entries.async_add(entry)
        registry = er.async_get(self.hass)
        station = registry.async_get_or_create(
            "media_player",
            "yandex_station",
            "alice-media-test",
            suggested_object_id=STATION.split(".", 1)[1],
            config_entry=entry,
        )
        entity_sources(self.hass)[station.entity_id] = {
            "domain": "yandex_station",
            "config_entry": entry.entry_id,
        }
        self.hass.states.async_set(STATION, "idle")
        self.hass.config.skip_pip = True
        await restore_state.async_load(self.hass, load_empty=True)
        self.assertTrue(await trace.async_setup(self.hass, {}))
        config = await automation_config.async_validate_config(
            self.hass, {"automation": deepcopy(self.alice["automation"])}
        )
        self.hass.state = CoreState.running
        self.assertTrue(await automation.async_setup(self.hass, config))
        await self.hass.async_block_till_done()
        manifest = load_yaml(str(ROOT / "packages/alice_media_commands.json"))
        marker = next(
            key
            for key, item in manifest.items()
            if item["target"] == "tv" and item["command"] == "up"
        )

        async def emit(instance="text_action", value=marker, entity=STATION) -> None:
            self.hass.bus.async_fire(
                "yandex_speaker",
                {"instance": instance, "value": value, "entity_id": entity},
                context=Context(),
            )
            await self.hass.async_block_till_done()

        await emit()
        self.assertEqual(
            self.appliance_calls(),
            [
                (
                    "remote.send_command",
                    {
                        "entity_id": [ANDROID_REMOTE],
                        "command": "KEYCODE_DPAD_UP",
                        "delay_secs": 0,
                    },
                )
            ],
        )
        self.calls.clear()
        for instance, value, entity in (
            ("tts", marker, STATION),
            ("text_action", marker + ".", STATION),
            ("text_action", "ничего не делай...,,::..,,...", STATION),
            ("text_action", marker, KODI),
            ("text_action", marker, "media_player.missing"),
        ):
            with self.subTest(instance=instance, value=value, entity=entity):
                await emit(instance, value, entity)
                self.assertEqual(self.appliance_calls(), [])
