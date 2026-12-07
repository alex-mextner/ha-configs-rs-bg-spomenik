"""Run the actual music-remote HA scripts with isolated states and service boundaries."""

from __future__ import annotations

import tempfile
import unittest
from contextlib import suppress
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from homeassistant import loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import (
    area_registry,
    category_registry,
    device_registry,
    entity_registry,
    floor_registry,
    issue_registry,
    label_registry,
)
from homeassistant.helpers.entity import entity_sources
from homeassistant.setup import async_setup_component

MA = "media_player.stantsiia_mini_gostinaia"
AISIS_MA = "media_player.yandex_mini2_rajg_airplay"
AISIS = "media_player.aisis_speaker_m00zrw3008rajg"
STOCK = "media_player.yandex_station_m0011hm00z86hg"
CONNECTED = "sensor.aisis_speaker_m00zrw3008rajg_connected"
NOTIFY = "notify.aisis_speaker_m00zrw3008rajg_notify"
SELECTOR = "input_select.music_remote_speaker_backend"
PREFERRED = "input_text.music_remote_ma_selected"
LAST = "input_text.music_remote_ma_last"
TV_MA = "media_player.gostinaia"
LAPTOP_MA = "media_player.noutbuk"
GROUP = "media_player.ma_test_group"
FEATURES = 1 | 4 | 8 | 16 | 32 | 512 | 1024 | 4096 | 16384
AISIS_FEATURES = 17461
PACKAGE = Path(__file__).resolve().parents[2] / "packages/music_remote.yaml"


class MusicRemoteTests(unittest.IsolatedAsyncioTestCase):
    """Verify music remote behavior."""

    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        loader.async_setup(self.hass)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        await self.hass.config_entries.async_initialize()
        device_registry.async_setup(self.hass)
        for registry in (
            area_registry,
            category_registry,
            device_registry,
            entity_registry,
            floor_registry,
            issue_registry,
            label_registry,
        ):
            await registry.async_load(self.hass)
        self.calls = []
        areas = area_registry.async_get(self.hass)
        self.living_room = areas.async_create("Гостиная").id
        self.studio = areas.async_create("Студия").id
        self.assertEqual(self.living_room, "gostinaia")
        self.ma_entry = ConfigEntry(
            data={},
            options={},
            domain="music_assistant",
            title="Fixture MA",
            source="user",
            unique_id=None,
            version=1,
            minor_version=1,
            discovery_keys=MappingProxyType({}),
            subentries_data=[],
        )
        # Register fixture provenance, as HA's MockConfigEntry.add_to_hass does,
        # without starting a real Music Assistant client or HTTP dependencies.
        self.hass.config_entries._entries[self.ma_entry.entry_id] = self.ma_entry
        self.ma_player_ids = {
            MA: STOCK,
            AISIS_MA: "up32ec3884",
            TV_MA: "cast-tv",
            LAPTOP_MA: "laptop-local",
            GROUP: "syncgroup-living",
        }
        registry = entity_registry.async_get(self.hass)
        for entity, area in (
            (STOCK, self.living_room),
            (MA, self.living_room),
            (AISIS, self.studio),
            (AISIS_MA, self.studio),
            (TV_MA, self.living_room),
            (LAPTOP_MA, self.studio),
            (GROUP, self.living_room),
        ):
            kwargs = {}
            if entity in self.ma_player_ids:
                device = device_registry.async_get(self.hass).async_get_or_create(
                    config_entry_id=self.ma_entry.entry_id,
                    identifiers={("music_assistant", self.ma_player_ids[entity])},
                )
                kwargs = {"config_entry": self.ma_entry, "device_id": device.id}
                entity_sources(self.hass)[entity] = {"domain": "music_assistant"}
            entry = registry.async_get_or_create(
                "media_player",
                "music_assistant" if kwargs else "test",
                entity,
                suggested_object_id=entity.split(".", 1)[1],
                **kwargs,
            )
            registry.async_update_entity(entry.entity_id, area_id=area)
        self.hass.states.async_set(SELECTOR, "Автоматически")
        self.set_player(
            MA,
            "idle",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
            media_title="Old queue title",
        )
        self.set_player(AISIS, "idle", features=AISIS_FEATURES, duid="M00ZRW3008RAJG")
        self.set_player(
            AISIS_MA,
            "idle",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        self.hass.states.async_set(CONNECTED, "on")
        self.set_player(STOCK, "idle")
        self.hass.states.async_set(NOTIFY, "unknown")
        for domain, services in {
            "media_player": [
                "media_play",
                "media_pause",
                "media_next_track",
                "media_previous_track",
                "media_stop",
                "volume_up",
                "volume_down",
                "volume_set",
                "volume_mute",
                "play_media",
            ],
            "notify": ["send_message"],
            "aisis_speaker": ["send_directive"],
        }.items():
            for service in services:
                self.register_boundary(domain, service)
        self.package = yaml.safe_load(PACKAGE.read_text()) if PACKAGE.exists() else {}
        if self.package:
            if self.package.get("input_text"):
                self.assertTrue(
                    await async_setup_component(
                        self.hass,
                        "input_text",
                        {"input_text": self.package["input_text"]},
                    )
                )
            self.hass.states.async_set(PREFERRED, "")
            self.hass.states.async_set(LAST, "")
            loaded = await async_setup_component(
                self.hass, "script", {"script": self.package["script"]}
            )
            self.assertTrue(
                loaded, "Music helper scripts must load in the real HA engine"
            )
            self.assertTrue(
                self.hass.services.has_service("script", "music_remote_command")
            )
            self.assertTrue(
                self.hass.services.has_service("script", "music_remote_resolve")
            )

    def register_boundary(self, domain, service, *, fail=False) -> None:
        async def receive(call) -> None:
            if fail:
                msg = "transport rejected"
                raise HomeAssistantError(msg)
            self.calls.append((domain, service, dict(call.data)))

        self.hass.services.async_register(domain, service, receive)

    def set_player(self, entity, state, features=FEATURES, **attributes: Any) -> None:
        data = {
            "supported_features": features,
            "volume_level": 0.5,
            "is_volume_muted": False,
            **attributes,
        }
        self.hass.states.async_set(entity, state, data)

    def use_aisis(self) -> None:
        entity_registry.async_get(self.hass).async_update_entity(
            AISIS, area_id=self.living_room
        )
        entity_registry.async_get(self.hass).async_update_entity(
            AISIS_MA, area_id=self.living_room
        )
        self.hass.states.async_set(SELECTOR, "AISIS")

    async def asyncTearDown(self) -> None:
        await self.hass.async_stop()
        self.temp.cleanup()

    async def resolve(self) -> Any:
        return await self.hass.services.async_call(
            "script", "music_remote_resolve", {}, blocking=True, return_response=True
        )

    async def command(self, command, **fields: Any) -> Any:
        return await self.hass.services.async_call(
            "script",
            "music_remote_command",
            {"command": command, **fields},
            blocking=True,
            return_response=True,
        )

    async def rejected(self, command, **fields: Any) -> None:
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
        self.assertIs(step.get("error"), True)  # noqa: FBT003  # Check boolean identity so truthy non-booleans cannot satisfy this assertion.
        self.assertIn("stop", step)
        self.assertEqual(self.calls, [])

    def only_call(self, domain, service, entity, **data: Any) -> None:
        self.assertEqual(self.calls, [(domain, service, {"entity_id": entity, **data})])

    async def test_default_idle_stale_ma_queue_routes_play_to_speaker(self) -> None:
        with suppress(ServiceNotFound):
            await self.command("play_pause")
        self.only_call("media_player", "media_play", STOCK)

    async def test_actual_ma_playback_routes_pause_to_ma(self) -> None:
        self.set_player(
            MA,
            "playing",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        self.set_player(AISIS, "playing", features=AISIS_FEATURES)
        await self.command("play_pause")
        self.only_call("media_player", "media_pause", MA)

    async def test_paused_ma_resumes_when_native_is_idle(self) -> None:
        self.hass.states.async_set(LAST, MA)
        self.set_player(
            MA,
            "paused",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        await self.command("play_pause")
        self.only_call("media_player", "media_play", MA)

    async def test_native_playing_wins_over_old_paused_ma(self) -> None:
        self.hass.states.async_set(LAST, MA)
        self.set_player(
            MA,
            "paused",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
            media_title="Old MA song",
        )
        self.set_player(STOCK, "playing", media_title="Native current song")
        await self.command("next")
        self.only_call("media_player", "media_next_track", STOCK)

    async def test_external_ma_session_does_not_claim_the_remote(self) -> None:
        self.set_player(
            MA, "playing", active_queue=None, app_id="External", source="AirPlay"
        )
        await self.command("previous")
        self.only_call("media_player", "media_previous_track", STOCK)

    async def test_external_session_with_stale_queue_is_not_ma_owned(self) -> None:
        self.set_player(
            MA,
            "playing",
            active_queue="up32ec3884",
            app_id="External",
            source="AirPlay",
        )
        await self.command("volume_up")
        self.only_call("media_player", "volume_up", STOCK)

    async def test_ma_group_queue_keeps_commands_on_the_bound_player(self) -> None:
        self.set_player(
            MA,
            "playing",
            active_queue="syncgroup-living",
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        await self.command("volume_down")
        self.only_call("media_player", "volume_down", MA)

    async def test_stock_firmware_is_selected_when_aisis_disconnected(self) -> None:
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player(STOCK, "playing")
        await self.command("play_pause")
        self.only_call("media_player", "media_pause", STOCK)

    async def test_stock_native_playback_wins_over_idle_aisis(self) -> None:
        self.set_player(STOCK, "playing")
        await self.command("next")
        self.only_call("media_player", "media_next_track", STOCK)

    async def test_explicit_backend_selects_same_speaker_without_guessing(self) -> None:
        self.hass.states.async_set(SELECTOR, "Яндекс")
        self.set_player(STOCK, "idle")
        await self.command("volume_set", volume_level=0.3)
        self.only_call("media_player", "volume_set", STOCK, volume_level=0.3)

    async def test_forced_unavailable_backend_does_not_jump_to_aisis(self) -> None:
        self.set_player(STOCK, "unavailable")
        self.hass.states.async_set(SELECTOR, "Яндекс")
        await self.rejected("play_pause")
        self.assertEqual(self.calls, [])

    async def test_unrelated_available_speaker_is_never_selected(self) -> None:
        self.set_player(STOCK, "unavailable")
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player("media_player.yandex_station_m10dst310hxnpk", "playing")
        await self.rejected("volume_up")
        self.assertEqual(self.calls, [])

    async def test_restored_native_entity_is_not_a_working_backend(self) -> None:
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player(STOCK, "playing", restored=True)
        await self.rejected("play_pause")
        self.assertEqual(self.calls, [])

    async def test_volume_set_is_dispatched_to_the_active_owner(self) -> None:
        self.set_player(
            MA,
            "playing",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        await self.command("volume_set", volume_level=0.7)
        self.only_call("media_player", "volume_set", MA, volume_level=0.7)

    async def test_invalid_volume_cannot_reach_any_backend(self) -> None:
        for value in [-0.1, 1.1, "not-a-volume", None]:
            with self.subTest(value=value):
                await self.rejected("volume_set", volume_level=value)
        self.assertEqual(self.calls, [])

    async def test_aisis_zero_volume_is_not_reported_as_mute(self) -> None:
        self.use_aisis()
        await self.rejected("volume_set", volume_level=0)
        self.assertEqual(self.calls, [])

    async def test_supported_mute_uses_observed_mute_state(self) -> None:
        self.set_player(
            MA,
            "playing",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
            is_volume_muted=True,
        )
        await self.command("mute_toggle")
        self.only_call("media_player", "volume_mute", MA, is_volume_muted=False)

    async def test_unsupported_aisis_mute_and_stop_send_nothing(self) -> None:
        self.use_aisis()
        for action in ["mute_toggle", "stop"]:
            with self.subTest(action=action):
                await self.rejected(action)
        self.assertEqual(self.calls, [])

    async def test_unknown_mute_feedback_cannot_invent_a_toggle(self) -> None:
        self.set_player(
            MA,
            "playing",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
            is_volume_muted=None,
        )
        await self.rejected("mute_toggle")
        self.assertEqual(self.calls, [])

    async def test_idle_info_does_not_read_the_stale_ma_title(self) -> None:
        await self.command("info")
        self.only_call(
            "media_player",
            "play_media",
            STOCK,
            media_content_type="text",
            media_content_id="Сейчас музыка не играет.",
        )

    async def test_ma_info_uses_actual_owner_but_speaks_on_the_speaker(self) -> None:
        self.set_player(
            MA,
            "playing",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
            media_title="Current title",
            media_artist="Current artist",
        )
        await self.command("info")
        self.only_call(
            "media_player",
            "play_media",
            STOCK,
            media_content_type="text",
            media_content_id="Сейчас играет Current artist — Current title.",
        )

    async def test_stock_info_uses_supported_text_adapter(self) -> None:
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player(STOCK, "playing", media_title="Native title")
        await self.command("info")
        self.only_call(
            "media_player",
            "play_media",
            STOCK,
            media_content_type="text",
            media_content_id="Сейчас играет Native title.",
        )

    async def test_bluetooth_targets_native_speaker_even_during_ma(self) -> None:
        self.set_player(
            MA,
            "playing",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        await self.command("bluetooth_enable")
        self.only_call(
            "media_player",
            "play_media",
            STOCK,
            media_content_type="command",
            media_content_id="Включи Bluetooth",
        )

    async def test_stock_bluetooth_uses_native_command_adapter(self) -> None:
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player(STOCK, "idle")
        await self.command("bluetooth_enable")
        self.only_call(
            "media_player",
            "play_media",
            STOCK,
            media_content_type="command",
            media_content_id="Включи Bluetooth",
        )

    async def test_unrecognized_command_is_an_error_not_a_noop(self) -> None:
        await self.rejected("like")
        self.assertEqual(self.calls, [])

    async def test_backend_error_propagates_without_retrying_another_owner(
        self,
    ) -> None:
        self.register_boundary("media_player", "media_next_track", fail=True)
        with self.assertRaisesRegex(HomeAssistantError, "transport rejected"):
            await self.command("next")
        self.assertEqual(self.calls, [])

    async def test_aisis_beeps_preserve_the_verified_iot_sound_payload(self) -> None:
        self.use_aisis()
        for command, value in [("beep_on", True), ("beep_off", False)]:
            self.calls.clear()
            await self.command(command)
            self.assertEqual(
                self.calls,
                [
                    (
                        "aisis_speaker",
                        "send_directive",
                        {
                            "duid": "M00ZRW3008RAJG",
                            "name": "smart_speaker_play_iot_sound",
                            "arguments": {"isPowerOn": value},
                        },
                    )
                ],
            )

    async def test_stock_beep_is_explicitly_skipped_without_interrupting_audio(
        self,
    ) -> None:
        self.hass.states.async_set(CONNECTED, "off")
        self.set_player(STOCK, "playing")
        result = await self.command("beep_on")
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "native_beep_unavailable")
        self.assertEqual(self.calls, [])

    async def test_resolve_reports_owner_without_any_external_service(self) -> None:
        result = await self.resolve()
        self.assertEqual(result["entity_id"], STOCK)
        self.assertEqual(result["speaker_backend"], "yandex")
        self.assertEqual(result["owner"], "speaker")
        self.assertEqual(self.calls, [])

    async def test_ma_playing_on_studio_output_controls_ma_in_music_mode(self) -> None:
        self.set_player(AISIS, "playing", features=AISIS_FEATURES)
        self.set_player(
            AISIS_MA,
            "playing",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        await self.command("volume_up")
        self.only_call("media_player", "volume_up", AISIS_MA)

    async def test_explicit_aisis_choice_is_rejected_while_it_is_in_studio(
        self,
    ) -> None:
        self.hass.states.async_set(SELECTOR, "AISIS")
        await self.rejected("volume_up")

    async def test_unknown_aisis_room_is_not_an_automatic_fallback(self) -> None:
        self.set_player(STOCK, "unavailable")
        entity_registry.async_get(self.hass).async_update_entity(AISIS, area_id=None)
        await self.rejected("play_pause")

    async def test_explicit_ma_choice_can_select_the_aisis_output(self) -> None:
        self.use_aisis()
        self.hass.states.async_set(PREFERRED, AISIS_MA)
        self.set_player(
            AISIS_MA,
            "playing",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        self.set_player(
            MA,
            "playing",
            active_queue="old-stock",
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        await self.command("next")
        self.only_call("media_player", "media_next_track", AISIS_MA)

    async def test_explicit_stock_ma_choice_wins_among_two_outputs(self) -> None:
        self.hass.states.async_set(PREFERRED, MA)
        self.set_player(
            MA,
            "playing",
            active_queue=STOCK,
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        self.set_player(
            AISIS_MA,
            "playing",
            active_queue="up32ec3884",
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        await self.command("next")
        self.only_call("media_player", "media_next_track", MA)

    def set_ma(self, entity, state="playing", queue=None, **attributes: Any) -> None:
        self.set_player(
            entity,
            state,
            active_queue=queue or self.ma_player_ids[entity],
            app_id="music_assistant",
            source="Music Assistant Queue",
            **attributes,
        )

    async def test_ma_on_tv_owns_music_controls_independent_of_speaker(self) -> None:
        self.set_ma(TV_MA)
        await self.command("play_pause")
        self.only_call("media_player", "media_pause", TV_MA)

    async def test_ma_on_laptop_works_without_a_living_room_speaker(self) -> None:
        self.set_player(STOCK, "unavailable")
        self.set_ma(LAPTOP_MA)
        await self.command("next")
        self.only_call("media_player", "media_next_track", LAPTOP_MA)

    async def test_native_studio_playback_without_ma_does_not_take_default(
        self,
    ) -> None:
        self.set_player(AISIS, "playing", features=AISIS_FEATURES)
        await self.command("volume_up")
        self.only_call("media_player", "volume_up", STOCK)

    async def test_canonical_wrapper_with_ma_attributes_is_not_a_real_ma_entity(
        self,
    ) -> None:
        self.set_player(
            "media_player.fake_tv_wrapper",
            "playing",
            active_queue="cast-tv",
            app_id="music_assistant",
            source="Music Assistant Queue",
        )
        await self.command("next")
        self.only_call("media_player", "media_next_track", STOCK)

    async def test_restored_ma_player_cannot_own_music_controls(self) -> None:
        self.set_ma(TV_MA, restored=True)
        await self.command("play_pause")
        self.only_call("media_player", "media_play", STOCK)

    async def test_explicit_ma_selection_wins_among_active_outputs(self) -> None:
        self.set_ma(TV_MA)
        self.set_ma(LAPTOP_MA)
        self.hass.states.async_set(PREFERRED, TV_MA)
        await self.command("volume_up")
        self.only_call("media_player", "volume_up", TV_MA)

    async def test_last_controlled_ma_context_wins_among_active_outputs(self) -> None:
        self.set_ma(TV_MA)
        self.set_ma(LAPTOP_MA)
        self.hass.states.async_set(LAST, TV_MA)
        await self.command("previous")
        self.only_call("media_player", "media_previous_track", TV_MA)

    async def test_auto_uses_most_recent_play_transition_not_metadata_updates(
        self,
    ) -> None:
        self.set_ma(TV_MA)
        self.set_ma(LAPTOP_MA)
        self.set_ma(TV_MA, media_title="A metadata refresh must not take the remote")
        result = await self.command("volume_down")
        self.only_call("media_player", "volume_down", LAPTOP_MA)
        self.assertEqual(result["ma_selection"], "latest_active")

    async def test_inactive_or_unavailable_preference_does_not_mask_active_ma(
        self,
    ) -> None:
        self.set_ma(TV_MA, "unavailable")
        self.set_ma(LAPTOP_MA)
        self.hass.states.async_set(PREFERRED, TV_MA)
        await self.command("next")
        self.only_call("media_player", "media_next_track", LAPTOP_MA)

    async def test_unrelated_paused_queue_does_not_replace_stock_default(self) -> None:
        self.set_ma(TV_MA, "paused")
        await self.command("play_pause")
        self.only_call("media_player", "media_play", STOCK)

    async def test_explicit_paused_context_can_resume(self) -> None:
        self.set_ma(TV_MA, "paused")
        self.hass.states.async_set(PREFERRED, TV_MA)
        await self.command("play_pause")
        self.only_call("media_player", "media_play", TV_MA)

    async def test_pause_then_play_retains_the_successfully_controlled_ma_queue(
        self,
    ) -> None:
        self.set_ma(TV_MA)
        await self.command("play_pause")
        self.only_call("media_player", "media_pause", TV_MA)
        self.assertEqual(self.hass.states.get(LAST).state, TV_MA)
        self.calls.clear()
        self.set_ma(TV_MA, "paused")
        await self.command("play_pause")
        self.only_call("media_player", "media_play", TV_MA)

    async def test_other_active_ma_wins_over_a_paused_context(self) -> None:
        self.set_ma(TV_MA, "paused")
        self.set_ma(LAPTOP_MA)
        self.hass.states.async_set(PREFERRED, TV_MA)
        await self.command("next")
        self.only_call("media_player", "media_next_track", LAPTOP_MA)

    async def test_buffering_ma_is_an_active_owner_and_can_be_paused(self) -> None:
        self.set_ma(TV_MA, "buffering")
        await self.command("play_pause")
        self.only_call("media_player", "media_pause", TV_MA)

    async def test_one_group_queue_uses_its_controller_not_a_newer_member(self) -> None:
        self.set_ma(GROUP, queue="syncgroup-living")
        self.set_ma(MA, queue="syncgroup-living")
        self.set_ma(TV_MA, queue="syncgroup-living")
        result = await self.command("volume_up")
        self.only_call("media_player", "volume_up", GROUP)
        self.assertEqual(result["ma_active_queues"], 1)

    async def test_explicit_group_member_keeps_its_selected_volume_target(self) -> None:
        self.set_ma(GROUP, queue="syncgroup-living")
        self.set_ma(MA, queue="syncgroup-living")
        self.hass.states.async_set(PREFERRED, MA)
        await self.command("volume_up")
        self.only_call("media_player", "volume_up", MA)

    async def test_failed_ma_command_does_not_replace_the_last_context(self) -> None:
        self.set_ma(TV_MA)
        self.register_boundary("media_player", "media_next_track", fail=True)
        with self.assertRaisesRegex(HomeAssistantError, "transport rejected"):
            await self.command("next")
        self.assertEqual(self.hass.states.get(LAST).state, "")

    async def test_ma_selection_is_a_real_entity_selector_without_playback(
        self,
    ) -> None:
        await self.hass.services.async_call(
            "script",
            "music_remote_select_ma_player",
            {"player": TV_MA},
            blocking=True,
            return_response=True,
        )
        self.assertEqual(self.hass.states.get(PREFERRED).state, TV_MA)
        self.assertEqual(self.calls, [])
        fields = self.package["script"]["music_remote_select_ma_player"]["fields"]
        self.assertEqual(
            fields["player"]["selector"]["entity"]["integration"], "music_assistant"
        )

    async def test_clearing_ma_selection_returns_to_automatic_context(self) -> None:
        self.hass.states.async_set(PREFERRED, TV_MA)
        self.hass.states.async_set(LAST, LAPTOP_MA)
        await self.hass.services.async_call(
            "script",
            "music_remote_select_ma_player",
            {"player": ""},
            blocking=True,
            return_response=True,
        )
        self.assertEqual(self.hass.states.get(PREFERRED).state, "")
        self.assertEqual(self.hass.states.get(LAST).state, "")
        self.assertEqual(self.calls, [])

    async def test_ma_info_from_another_output_still_speaks_on_stock_speaker(
        self,
    ) -> None:
        self.set_ma(TV_MA, media_title="TV music", media_artist="Artist")
        await self.command("info")
        self.only_call(
            "media_player",
            "play_media",
            STOCK,
            media_content_type="text",
            media_content_id="Сейчас играет Artist — TV music.",
        )


if __name__ == "__main__":
    unittest.main()
