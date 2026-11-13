"""Run the actual music-remote HA scripts with isolated states and service boundaries."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from homeassistant import loader
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.setup import async_setup_component
from homeassistant.helpers import (area_registry, category_registry, device_registry,
                                   entity_registry, floor_registry, issue_registry, label_registry)

MA = "media_player.stantsiia_mini_gostinaia"
AISIS_MA = "media_player.yandex_mini2_rajg_airplay"
AISIS = "media_player.aisis_speaker_m00zrw3008rajg"
STOCK = "media_player.yandex_station_m0011hm00z86hg"
CONNECTED = "sensor.aisis_speaker_m00zrw3008rajg_connected"
NOTIFY = "notify.aisis_speaker_m00zrw3008rajg_notify"
SELECTOR = "input_select.music_remote_speaker_backend"
FEATURES = 1 | 4 | 8 | 16 | 32 | 512 | 1024 | 4096 | 16384
AISIS_FEATURES = 17461
PACKAGE = Path(__file__).resolve().parents[2] / "packages/music_remote.yaml"


class MusicRemoteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        loader.async_setup(self.hass)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        await self.hass.config_entries.async_initialize()
        device_registry.async_setup(self.hass)
        for registry in (area_registry, category_registry, device_registry,
                         entity_registry, floor_registry, issue_registry, label_registry):
            await registry.async_load(self.hass)
        self.calls = []
        areas = area_registry.async_get(self.hass)
        self.living_room = areas.async_create("Гостиная").id
        self.studio = areas.async_create("Студия").id
        self.assertEqual(self.living_room, "gostinaia")
        registry = entity_registry.async_get(self.hass)
        for entity, area in ((STOCK, self.living_room), (MA, self.living_room),
                             (AISIS, self.studio), (AISIS_MA, self.studio)):
            entry = registry.async_get_or_create(
                "media_player", "test", entity,
                suggested_object_id=entity.split(".", 1)[1])
            registry.async_update_entity(entry.entity_id, area_id=area)
        self.hass.states.async_set(SELECTOR, "Автоматически")
        self.set_player(MA, "idle", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue",
                        media_title="Old queue title")
        self.set_player(AISIS, "idle", features=AISIS_FEATURES, duid="M00ZRW3008RAJG")
        self.set_player(AISIS_MA, "idle", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue")
        self.hass.states.async_set(CONNECTED, "on")
        self.set_player(STOCK, "idle")
        self.hass.states.async_set(NOTIFY, "unknown")
        for domain, services in {
            "media_player": ["media_play", "media_pause", "media_next_track",
                             "media_previous_track", "media_stop", "volume_up",
                             "volume_down", "volume_set", "volume_mute", "play_media"],
            "notify": ["send_message"],
            "aisis_speaker": ["send_directive"],
        }.items():
            for service in services:
                self.register_boundary(domain, service)
        self.package = yaml.safe_load(PACKAGE.read_text()) if PACKAGE.exists() else {}
        if self.package:
            loaded = await async_setup_component(
                self.hass, "script", {"script": self.package["script"]}
            )
            self.assertTrue(loaded, "Music helper scripts must load in the real HA engine")
            self.assertTrue(self.hass.services.has_service("script", "music_remote_command"))
            self.assertTrue(self.hass.services.has_service("script", "music_remote_resolve"))

    def register_boundary(self, domain, service, fail=False):
        async def receive(call):
            if fail:
                raise HomeAssistantError("transport rejected")
            self.calls.append((domain, service, dict(call.data)))
        self.hass.services.async_register(domain, service, receive)

    def set_player(self, entity, state, features=FEATURES, **attributes):
        data = {"supported_features": features, "volume_level": 0.5,
                "is_volume_muted": False, **attributes}
        self.hass.states.async_set(entity, state, data)

    def use_aisis(self):
        entity_registry.async_get(self.hass).async_update_entity(
            AISIS, area_id=self.living_room)
        entity_registry.async_get(self.hass).async_update_entity(
            AISIS_MA, area_id=self.living_room)
        self.hass.states.async_set(SELECTOR, "AISIS")

    async def asyncTearDown(self):
        await self.hass.async_stop()
        self.temp.cleanup()

    async def resolve(self):
        return await self.hass.services.async_call(
            "script", "music_remote_resolve", {}, blocking=True, return_response=True
        )

    async def command(self, command, **fields):
        return await self.hass.services.async_call(
            "script", "music_remote_command", {"command": command, **fields},
            blocking=True, return_response=True,
        )

    async def rejected(self, command, **fields):
        # HA stop:error aborts the trace and returns an empty service response.
        # Check the real trace, not an unrelated exception or a silent no-op.
        response = await self.command(command, **fields)
        self.assertEqual(response, {})
        traces = self.hass.data["trace"]["script.music_remote_command"].runs
        trace = next(reversed(traces.values())).as_extended_dict()
        self.assertEqual(trace["script_execution"], "aborted")
        step = self.package["script"]["music_remote_command"]
        for part in trace["last_step"].split("/"):
            step = step[int(part)] if part.isdigit() else step[part]
        self.assertIs(step.get("error"), True)
        self.assertIn("stop", step)
        self.assertEqual(self.calls, [])

    def only_call(self, domain, service, entity, **data):
        self.assertEqual(self.calls, [
            (domain, service, {"entity_id": entity, **data})
        ])

    async def test_default_idle_stale_ma_queue_routes_play_to_speaker(self):
        try:
            await self.command("play_pause")
        except ServiceNotFound:
            pass  # The first red run has no package yet; the observable call is still missing.
        self.only_call("media_player", "media_play", STOCK)

    async def test_actual_ma_playback_routes_pause_to_ma(self):
        self.set_player(MA, "playing", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue")
        self.set_player(AISIS, "playing", features=AISIS_FEATURES)
        await self.command("play_pause")
        self.only_call("media_player", "media_pause", MA)

    async def test_paused_ma_resumes_when_native_is_idle(self):
        self.set_player(MA, "paused", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue")
        await self.command("play_pause")
        self.only_call("media_player", "media_play", MA)

    async def test_native_playing_wins_over_old_paused_ma(self):
        self.set_player(MA, "paused", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue",
                        media_title="Old MA song")
        self.set_player(STOCK, "playing", media_title="Native current song")
        await self.command("next")
        self.only_call("media_player", "media_next_track", STOCK)

    async def test_external_ma_session_does_not_claim_the_remote(self):
        self.set_player(MA, "playing", active_queue=None,
                        app_id="External", source="AirPlay")
        await self.command("previous")
        self.only_call("media_player", "media_previous_track", STOCK)

    async def test_external_session_with_stale_queue_is_not_ma_owned(self):
        self.set_player(MA, "playing", active_queue="up32ec3884",
                        app_id="External", source="AirPlay")
        await self.command("volume_up")
        self.only_call("media_player", "volume_up", STOCK)

    async def test_ma_group_queue_keeps_commands_on_the_bound_player(self):
        self.set_player(MA, "playing", active_queue="syncgroup-living",
                        app_id="music_assistant", source="Music Assistant Queue")
        await self.command("volume_down")
        self.only_call("media_player", "volume_down", MA)

    async def test_stock_firmware_is_selected_when_aisis_disconnected(self):
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player(STOCK, "playing")
        await self.command("play_pause")
        self.only_call("media_player", "media_pause", STOCK)

    async def test_stock_native_playback_wins_over_idle_aisis(self):
        self.set_player(STOCK, "playing")
        await self.command("next")
        self.only_call("media_player", "media_next_track", STOCK)

    async def test_explicit_backend_selects_same_speaker_without_guessing(self):
        self.hass.states.async_set(SELECTOR, "Яндекс")
        self.set_player(STOCK, "idle")
        await self.command("volume_set", volume_level=0.3)
        self.only_call("media_player", "volume_set", STOCK, volume_level=0.3)

    async def test_forced_unavailable_backend_does_not_jump_to_aisis(self):
        self.set_player(STOCK, "unavailable")
        self.hass.states.async_set(SELECTOR, "Яндекс")
        await self.rejected("play_pause")
        self.assertEqual(self.calls, [])

    async def test_unrelated_available_speaker_is_never_selected(self):
        self.set_player(STOCK, "unavailable")
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player("media_player.yandex_station_m10dst310hxnpk", "playing")
        await self.rejected("volume_up")
        self.assertEqual(self.calls, [])

    async def test_restored_native_entity_is_not_a_working_backend(self):
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player(STOCK, "playing", restored=True)
        await self.rejected("play_pause")
        self.assertEqual(self.calls, [])

    async def test_volume_set_is_dispatched_to_the_active_owner(self):
        self.set_player(MA, "playing", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue")
        await self.command("volume_set", volume_level=0.7)
        self.only_call("media_player", "volume_set", MA, volume_level=0.7)

    async def test_invalid_volume_cannot_reach_any_backend(self):
        for value in [-0.1, 1.1, "not-a-volume", None]:
            with self.subTest(value=value):
                await self.rejected("volume_set", volume_level=value)
        self.assertEqual(self.calls, [])

    async def test_aisis_zero_volume_is_not_reported_as_mute(self):
        self.use_aisis()
        await self.rejected("volume_set", volume_level=0)
        self.assertEqual(self.calls, [])

    async def test_supported_mute_uses_observed_mute_state(self):
        self.set_player(MA, "playing", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue",
                        is_volume_muted=True)
        await self.command("mute_toggle")
        self.only_call("media_player", "volume_mute", MA, is_volume_muted=False)

    async def test_unsupported_aisis_mute_and_stop_send_nothing(self):
        self.use_aisis()
        for action in ["mute_toggle", "stop"]:
            with self.subTest(action=action):
                await self.rejected(action)
        self.assertEqual(self.calls, [])

    async def test_unknown_mute_feedback_cannot_invent_a_toggle(self):
        self.set_player(MA, "playing", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue",
                        is_volume_muted=None)
        await self.rejected("mute_toggle")
        self.assertEqual(self.calls, [])

    async def test_idle_info_does_not_read_the_stale_ma_title(self):
        await self.command("info")
        self.only_call("media_player", "play_media", STOCK,
                       media_content_type="text",
                       media_content_id="Сейчас музыка не играет.")

    async def test_ma_info_uses_actual_owner_but_speaks_on_the_speaker(self):
        self.set_player(MA, "playing", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue",
                        media_title="Current title", media_artist="Current artist")
        await self.command("info")
        self.only_call("media_player", "play_media", STOCK,
                       media_content_type="text",
                       media_content_id="Сейчас играет Current artist — Current title.")

    async def test_stock_info_uses_supported_text_adapter(self):
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player(STOCK, "playing", media_title="Native title")
        await self.command("info")
        self.only_call("media_player", "play_media", STOCK,
                       media_content_type="text",
                       media_content_id="Сейчас играет Native title.")

    async def test_bluetooth_targets_native_speaker_even_during_ma(self):
        self.set_player(MA, "playing", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue")
        await self.command("bluetooth_enable")
        self.only_call("media_player", "play_media", STOCK,
                       media_content_type="command",
                       media_content_id="Включи Bluetooth")

    async def test_stock_bluetooth_uses_native_command_adapter(self):
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player(STOCK, "idle")
        await self.command("bluetooth_enable")
        self.only_call("media_player", "play_media", STOCK,
                       media_content_type="command",
                       media_content_id="Включи Bluetooth")

    async def test_unrecognized_command_is_an_error_not_a_noop(self):
        await self.rejected("like")
        self.assertEqual(self.calls, [])

    async def test_backend_error_propagates_without_retrying_another_owner(self):
        self.register_boundary("media_player", "media_next_track", fail=True)
        with self.assertRaisesRegex(HomeAssistantError, "transport rejected"):
            await self.command("next")
        self.assertEqual(self.calls, [])

    async def test_aisis_beeps_preserve_the_verified_iot_sound_payload(self):
        self.use_aisis()
        for command, value in [("beep_on", True), ("beep_off", False)]:
            self.calls.clear()
            await self.command(command)
            self.assertEqual(self.calls, [
                ("aisis_speaker", "send_directive", {
                    "duid": "M00ZRW3008RAJG", "name": "smart_speaker_play_iot_sound",
                    "arguments": {"isPowerOn": value},
                })
            ])

    async def test_stock_beep_is_explicitly_skipped_without_interrupting_audio(self):
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player(STOCK, "playing")
        result = await self.command("beep_on")
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "native_beep_unavailable")
        self.assertEqual(self.calls, [])

    async def test_resolve_reports_owner_without_any_external_service(self):
        result = await self.resolve()
        self.assertEqual(result["entity_id"], STOCK)
        self.assertEqual(result["speaker_backend"], "yandex")
        self.assertEqual(result["owner"], "speaker")
        self.assertEqual(self.calls, [])

    async def test_playing_studio_aisis_and_ma_cannot_take_living_room_keys(self):
        self.set_player(AISIS, "playing", features=AISIS_FEATURES)
        self.set_player(AISIS_MA, "playing", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue")
        await self.command("volume_up")
        self.only_call("media_player", "volume_up", STOCK)

    async def test_explicit_aisis_choice_is_rejected_while_it_is_in_studio(self):
        self.hass.states.async_set(SELECTOR, "AISIS")
        await self.rejected("volume_up")

    async def test_unknown_aisis_room_is_not_an_automatic_fallback(self):
        self.set_player(STOCK, "unavailable")
        entity_registry.async_get(self.hass).async_update_entity(AISIS, area_id=None)
        await self.rejected("play_pause")

    async def test_aisis_can_be_used_after_explicit_move_to_living_room(self):
        self.use_aisis()
        self.set_player(AISIS_MA, "playing", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue")
        self.set_player(MA, "playing", active_queue="old-stock",
                        app_id="music_assistant", source="Music Assistant Queue")
        await self.command("next")
        self.only_call("media_player", "media_next_track", AISIS_MA)

    async def test_stock_ma_owner_does_not_select_studio_airplay(self):
        self.set_player(MA, "playing", active_queue=STOCK,
                        app_id="music_assistant", source="Music Assistant Queue")
        self.set_player(AISIS_MA, "playing", active_queue="up32ec3884",
                        app_id="music_assistant", source="Music Assistant Queue")
        await self.command("next")
        self.only_call("media_player", "media_next_track", MA)


if __name__ == "__main__":
    unittest.main()
