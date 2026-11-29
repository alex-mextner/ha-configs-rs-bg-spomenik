# Copyright (c) 2026 Alex Ultra
"""Real HA tests for room speech; only physical speaker services are simulated."""

from __future__ import annotations

import asyncio
import importlib.util
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import yaml
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.config import merge_packages_config
from homeassistant.core import Context
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import entity_registry
from homeassistant.util import dt as dt_util

from custom_components import remote_announcements as integration
from custom_components.remote_announcements.text import RoomAnnouncements

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = yaml.safe_load((ROOT / "packages/petkit_fountain.yaml").read_text())
PROBLEM = "binary_sensor.petkit_ctw3_100_warning_water_missing"
VOICE = "input_boolean.petkit_fountain_voice"
BEDROOM = "media_player.yandex_station_m10dst310hxnpk"


class RoomSpeechTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the shared lock, real registry, native transport and recovery."""

    async def asyncSetUp(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "remote_text_fixture",
            Path(__file__).with_name("test_remote_announcements_ha.py"),
        )
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        self.fixture = helper.RuntimeTests()
        await self.fixture.asyncSetUp()
        self.hass = self.fixture.hass
        await self.fixture.manager.close()
        config = integration.CONFIG_SCHEMA(
            {
                integration.DOMAIN: {
                    **helper.CONFIG,
                    **PACKAGE[integration.DOMAIN],
                }
            }
        )[integration.DOMAIN]
        self.manager = integration.Manager(self.hass, config)
        self.fixture.manager = self.manager
        self.controller = RoomAnnouncements(self.manager)
        self.controller.register()
        registry = entity_registry.async_get(self.hass)
        entry = registry.async_get_or_create(
            "media_player",
            "yandex_station",
            "fixture-bedroom",
            suggested_object_id=BEDROOM.split(".", 1)[1],
        )
        registry.async_update_entity(entry.entity_id, area_id="spalnia")
        self.hass.states.async_set(
            BEDROOM,
            "paused",
            {
                "volume_level": 0.2,
                "is_volume_muted": False,
                "alice_state": "IDLE",
            },
        )
        self.hass.states.async_set(PROBLEM, "on")
        self.hass.states.async_set(VOICE, "on")
        self.clock = patch(
            "custom_components.remote_announcements.text.dt_util.now",
            return_value=datetime(2026, 11, 28, 12, tzinfo=dt_util.UTC),
        )
        self.clock.start()
        self.addCleanup(self.clock.stop)

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        await self.fixture.asyncTearDown()

    async def announce(self, **kwargs: Any) -> dict[str, str]:
        return await self.hass.services.async_call(
            "remote_announcements",
            "announce_text",
            {
                "room": "spalnia",
                "message": "Поилке в спальне требуется внимание.",
                "condition_entity": PROBLEM,
                "condition_last_changed": self.hass.states.get(
                    PROBLEM
                ).last_changed.isoformat(),
                **kwargs,
            },
            blocking=True,
            return_response=True,
        )

    def volumes(self) -> list[float]:
        return [
            data["volume_level"]
            for service, data in self.fixture.calls
            if service == "volume_set"
        ]

    async def test_idle_bedroom_uses_four_and_restores_without_living_room(
        self,
    ) -> None:
        result = await self.announce()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.volumes(), [0.4, 0.2])
        self.assertTrue(
            all(data["entity_id"] == BEDROOM for _, data in self.fixture.calls)
        )

    async def test_actual_media_uses_six_but_busy_native_speech_is_not_interrupted(
        self,
    ) -> None:
        self.hass.states.async_set(
            BEDROOM,
            "playing",
            {
                "volume_level": 0.2,
                "is_volume_muted": False,
                "alice_state": "IDLE",
                "media_content_id": "actual-track",
            },
        )
        await self.announce()
        self.assertEqual(self.volumes(), [0.6, 0.2])
        self.fixture.calls.clear()
        self.hass.states.async_set(
            BEDROOM,
            "playing",
            {
                "volume_level": 0.2,
                "is_volume_muted": False,
                "alice_state": "SPEAKING",
            },
        )
        self.assertEqual(self.manager.label_volume(0.2, entities=[BEDROOM]), 0.4)
        self.assertEqual(
            (await self.announce())["reason"], "speaker_busy_or_unconfirmed"
        )
        self.assertEqual(self.fixture.calls, [])

    async def test_recovery_while_waiting_for_shared_lock_cancels_speech(self) -> None:
        async with self.manager.playback_lock:
            pending = asyncio.create_task(self.announce())
            await asyncio.sleep(0)
            self.hass.states.async_set(PROBLEM, "off")
        self.assertEqual((await pending)["status"], "skipped")
        self.assertEqual(self.fixture.calls, [])

    async def test_recovery_after_temporary_volume_prevents_dispatch_and_restores(
        self,
    ) -> None:
        original = self.fixture.media

        async def recover(call) -> None:
            await original(call)
            if call.data.get("volume_level") == 0.4:
                self.hass.states.async_set(PROBLEM, "off")

        self.hass.services.async_register("media_player", "volume_set", recover)
        self.assertEqual((await self.announce())["status"], "skipped")
        self.assertEqual(self.volumes(), [0.4, 0.2])
        self.assertFalse(
            any(service == "send_command" for service, _ in self.fixture.calls)
        )

    async def test_user_volume_change_is_preserved(self) -> None:
        self.fixture.manual_volume = 0.7
        await self.announce()
        self.assertEqual(self.volumes(), [0.4])
        self.assertEqual(self.hass.states.get(BEDROOM).attributes["volume_level"], 0.7)

    async def test_pending_room_recovery_blocks_repeated_speech(self) -> None:
        self.hass.states.async_set(
            BEDROOM,
            "paused",
            {
                "volume_level": 0.4,
                "is_volume_muted": False,
                "alice_state": "IDLE",
            },
        )
        await self.hass.async_block_till_done()
        self.manager.volume_recovery[BEDROOM] = integration.VolumeRestore(0.2, 0.4)
        result = await self.announce()
        self.assertEqual(result["reason"], "yandex_volume_recovery_pending")
        self.assertEqual(self.fixture.calls, [])

    async def test_room_recovery_observer_retires_actual_restored_level(self) -> None:
        self.manager.volume_recovery[BEDROOM] = integration.VolumeRestore(0.2, 0.4)
        self.hass.states.async_set(
            BEDROOM,
            "paused",
            {
                "volume_level": 0.2,
                "is_volume_muted": False,
                "alice_state": "IDLE",
                "fresh_report": True,
            },
        )
        await self.hass.async_block_till_done()
        self.assertNotIn(BEDROOM, self.manager.volume_recovery)
        self.assertEqual(
            self.manager.recovery_reason(BEDROOM, "pending"),
            "yandex_volume_recovery_pending",
        )

    async def test_quiet_hours_and_moved_or_unavailable_speaker_do_not_fall_back(
        self,
    ) -> None:
        with patch(
            "custom_components.remote_announcements.text.dt_util.now",
            return_value=datetime(2026, 11, 28, 23, tzinfo=dt_util.UTC),
        ):
            self.assertEqual((await self.announce())["status"], "skipped")
        entity_registry.async_get(self.hass).async_update_entity(
            BEDROOM, area_id="other"
        )
        self.assertEqual((await self.announce())["status"], "skipped")
        entity_registry.async_get(self.hass).async_update_entity(
            BEDROOM, area_id="spalnia"
        )
        self.hass.states.async_set(BEDROOM, "unavailable")
        self.assertEqual((await self.announce())["status"], "not_delivered")
        self.assertEqual(self.fixture.calls, [])

    async def test_user_needs_control_permission_for_the_selected_speaker(self) -> None:
        self.hass.auth = SimpleNamespace(async_get_user=AsyncMock(return_value=None))
        payload = {
            "room": "spalnia",
            "message": "Проверка",
            "condition_entity": PROBLEM,
            "condition_state": "on",
        }
        call = SimpleNamespace(data=payload, context=Context(user_id="missing"))
        for room in ("spalnia", "not-configured"):
            with self.subTest(user="unknown", room=room):
                payload["room"] = room
                with self.assertRaises(UnknownUser):
                    await self.controller.announce(call)
        self.hass.auth.async_get_user.return_value = SimpleNamespace(
            is_admin=False, permissions=SimpleNamespace(check_entity=lambda *_: False)
        )
        for room in ("spalnia", "not-configured"):
            with self.subTest(user="no-permissions", room=room):
                payload["room"] = room
                with self.assertRaises(Unauthorized):
                    await self.controller.announce(call)
        self.hass.auth.async_get_user.return_value = SimpleNamespace(is_admin=True)
        self.assertEqual(
            await self.controller.announce(call),
            {"status": "skipped", "reason": "room_not_configured"},
        )
        call.context = Context()
        self.assertEqual(
            await self.controller.announce(call),
            {"status": "skipped", "reason": "room_not_configured"},
        )
        self.assertEqual(self.fixture.calls, [])

    async def test_room_package_merges_with_existing_controller_configuration(
        self,
    ) -> None:
        existing = yaml.safe_load(
            (ROOT / "packages/remote_announcements.yaml").read_text()
        )
        component = SimpleNamespace(
            async_get_component=AsyncMock(return_value=integration),
            async_get_platform=AsyncMock(side_effect=ImportError),
        )
        errors = Mock()
        merged = {}
        with patch(
            "homeassistant.config.async_get_integration_with_requirements",
            AsyncMock(return_value=component),
        ):
            await merge_packages_config(
                self.hass,
                merged,
                {
                    "existing": {integration.DOMAIN: existing[integration.DOMAIN]},
                    "fountain": {integration.DOMAIN: PACKAGE[integration.DOMAIN]},
                },
                _log_pkg_error=errors,
            )
        errors.assert_not_called()
        validated = integration.CONFIG_SCHEMA(merged)[integration.DOMAIN]
        self.assertEqual(validated["yandex_entity"], self.fixture.entity)
        self.assertEqual(validated["rooms"]["spalnia"]["speaker"], BEDROOM)

    async def test_speaker_control_requires_read_access_to_all_state_sources(
        self,
    ) -> None:
        player = "media_player.room_facade"
        owner = "media_player.private_owner"
        public_owner = "media_player.public_owner"
        self.manager.config["rooms"]["spalnia"]["playback_entities"] = [BEDROOM, player]
        self.hass.states.async_set(owner, "playing")
        self.hass.states.async_set(public_owner, "playing")
        call = SimpleNamespace(
            data={
                "room": "spalnia",
                "message": "Проверка",
                "condition_entity": PROBLEM,
                "condition_state": "on",
                "condition_last_changed": self.hass.states.get(
                    PROBLEM
                ).last_changed.isoformat(),
            },
            context=Context(user_id="restricted"),
        )
        for private_entity in (BEDROOM, PROBLEM, VOICE, player, owner):
            with self.subTest(private_entity=private_entity):

                def can_read(entity, permission, blocked=private_entity) -> bool:
                    return (entity == BEDROOM and permission == POLICY_CONTROL) or (
                        entity != blocked and permission == POLICY_READ
                    )

                permission_check = Mock(side_effect=can_read)
                self.hass.auth = SimpleNamespace(
                    async_get_user=AsyncMock(
                        return_value=SimpleNamespace(
                            is_admin=False,
                            permissions=SimpleNamespace(check_entity=permission_check),
                        )
                    )
                )
                self.hass.states.async_set(
                    player, "playing", {"media_control_entity_id": public_owner}
                )
                async with self.manager.playback_lock:
                    pending = asyncio.create_task(self.controller.announce(call))
                    await asyncio.sleep(0)
                    if private_entity == owner:
                        self.assertFalse(pending.done())
                        permission_check.assert_any_call(VOICE, POLICY_READ)
                        self.assertNotIn(
                            public_owner,
                            [
                                record.args[0]
                                for record in permission_check.call_args_list
                            ],
                        )
                        # Re-resolve a facade owner after the queued call gets the lock.
                        self.hass.states.async_set(
                            player, "playing", {"media_control_entity_id": owner}
                        )
                with self.assertRaises(Unauthorized) as denied:
                    await pending
                self.assertEqual(denied.exception.entity_id, private_entity)
        self.assertEqual(self.fixture.calls, [])
        self.hass.auth.async_get_user.return_value.permissions.check_entity = (
            lambda *_: True
        )
        self.assertEqual((await self.controller.announce(call))["status"], "completed")
        self.assertEqual(self.volumes(), [0.6, 0.2])

    async def test_expired_unobserved_volume_write_allows_fresh_room_request(
        self,
    ) -> None:
        prior = self.manager.playback("yandex", BEDROOM, playback_entities=[BEDROOM])
        prior.raised = True
        prior.initial_admitted = time.time() - 10
        prior.cleanup_deadline = time.monotonic() - 1
        self.manager.late_initials[BEDROOM] = prior
        self.assertEqual((await self.announce())["status"], "completed")
        self.assertNotIn(BEDROOM, self.manager.late_initials)
        self.assertEqual(self.volumes(), [0.4, 0.2])

    async def test_recovery_and_reactivation_cannot_revive_a_queued_old_announcement(
        self,
    ) -> None:
        async with self.manager.playback_lock:
            pending = asyncio.create_task(self.announce())
            await asyncio.sleep(0)
            self.hass.states.async_set(PROBLEM, "off")
            self.hass.states.async_set(PROBLEM, "on")
        self.assertEqual((await pending)["status"], "skipped")
        self.assertEqual(self.fixture.calls, [])

    async def test_previous_utterance_ending_during_preparation_cannot_complete_new_speech(
        self,
    ) -> None:
        original = self.fixture.media

        async def prepare_with_prior_utterance(call) -> None:
            await original(call)
            if call.data.get("volume_level") == 0.4:
                attrs = dict(self.hass.states.get(BEDROOM).attributes)
                self.hass.states.async_set(
                    BEDROOM, "paused", {**attrs, "alice_state": "SPEAKING"}
                )
                await asyncio.sleep(0)
                self.hass.states.async_set(
                    BEDROOM, "paused", {**attrs, "alice_state": "IDLE"}
                )
                await asyncio.sleep(0)

        acknowledged = asyncio.Event()

        async def native(call) -> dict[str, str]:
            self.fixture.calls.append((call.service, dict(call.data)))
            acknowledged.set()
            return {"status": "SUCCESS"}

        self.hass.services.async_register(
            "media_player", "volume_set", prepare_with_prior_utterance
        )
        self.hass.services.async_register(
            "yandex_station",
            "send_command",
            native,
            supports_response=integration.SupportsResponse.OPTIONAL,
        )
        pending = asyncio.create_task(self.announce())
        await asyncio.wait_for(acknowledged.wait(), 1)
        await asyncio.sleep(0)
        self.assertFalse(pending.done())
        self.assertEqual(self.volumes(), [0.4])
        attrs = dict(self.hass.states.get(BEDROOM).attributes)
        self.hass.states.async_set(
            BEDROOM, "paused", {**attrs, "alice_state": "SPEAKING"}
        )
        await asyncio.sleep(0)
        self.assertFalse(pending.done())
        self.hass.states.async_set(BEDROOM, "paused", {**attrs, "alice_state": "IDLE"})
        self.assertEqual((await asyncio.wait_for(pending, 1))["status"], "completed")
        self.assertEqual(self.volumes(), [0.4, 0.2])

    async def test_new_speech_can_finish_before_native_acknowledgement(self) -> None:
        ack = asyncio.Event()
        started = asyncio.Event()
        self.fixture.hold_ack["send_command"] = ack
        self.fixture.ack_started["send_command"] = started
        pending = asyncio.create_task(self.announce())
        await asyncio.wait_for(started.wait(), 1)
        self.assertFalse(pending.done())
        ack.set()
        self.assertEqual((await asyncio.wait_for(pending, 1))["status"], "completed")
        self.assertEqual(self.volumes(), [0.4, 0.2])

    async def test_native_failures_keep_volume_until_observed_speech_ends(self) -> None:
        for error_type, reason in (
            (None, "yandex_native_ack_timeout"),
            (HomeAssistantError, "HomeAssistantError"),
            (ServiceValidationError, "ServiceValidationError"),
        ):
            with self.subTest(error_type=error_type):
                self.fixture.calls.clear()
                self.hass.states.async_set(
                    BEDROOM,
                    "paused",
                    {
                        "volume_level": 0.9,
                        "is_volume_muted": False,
                        "alice_state": "IDLE",
                    },
                )
                started = asyncio.Event()

                async def native(
                    call, *, failure_type=error_type, signal=started
                ) -> dict[str, str]:
                    self.fixture.calls.append((call.service, dict(call.data)))
                    attrs = dict(self.hass.states.get(BEDROOM).attributes)
                    self.hass.states.async_set(
                        BEDROOM, "paused", {**attrs, "alice_state": "SPEAKING"}
                    )
                    await asyncio.sleep(0)
                    signal.set()
                    if failure_type is not None:
                        message = "simulated native service failure"
                        raise failure_type(message)
                    return {"error": "TimeoutError('simulated lost acknowledgement')"}

                self.hass.services.async_register(
                    "yandex_station",
                    "send_command",
                    native,
                    supports_response=integration.SupportsResponse.OPTIONAL,
                )
                pending = asyncio.create_task(self.announce())
                await asyncio.wait_for(started.wait(), 1)
                try:
                    done, _ = await asyncio.wait({pending}, timeout=0.05)
                    self.assertFalse(done)
                    self.assertTrue(self.manager.playback_lock.locked())
                    self.assertEqual(self.volumes(), [0.4])
                finally:
                    attrs = dict(self.hass.states.get(BEDROOM).attributes)
                    self.hass.states.async_set(
                        BEDROOM, "paused", {**attrs, "alice_state": "IDLE"}
                    )
                    result = await asyncio.wait_for(pending, 1)
                self.assertEqual(result["status"], "not_delivered")
                self.assertEqual(result["reason"], reason)
                self.assertEqual(self.volumes(), [0.4, 0.9])

    async def test_service_unload_after_preparation_restores_without_speech_wait(
        self,
    ) -> None:
        prepare = self.manager.prepare_playback

        async def unload_after_preparation(playback) -> None:
            await prepare(playback)
            self.hass.services.async_remove("yandex_station", "send_command")

        with patch.object(
            self.manager, "prepare_playback", side_effect=unload_after_preparation
        ):
            result = await asyncio.wait_for(self.announce(), 1)
        self.assertEqual(
            result, {"status": "not_delivered", "reason": "ServiceNotFound"}
        )
        self.assertEqual(self.volumes(), [0.4, 0.2])
        self.assertFalse(self.manager.playback_lock.locked())
        self.assertFalse(self.manager.services.pending)
        self.assertNotIn("send_command", [name for name, _ in self.fixture.calls])

    async def test_native_predispatch_rejections_restore_and_preserve_authorization(
        self,
    ) -> None:
        for error_type in (ServiceValidationError, Unauthorized):
            with self.subTest(error_type=error_type):
                self.fixture.calls.clear()

                async def reject(_call, *, failure_type=error_type) -> None:
                    raise failure_type

                self.hass.services.async_register(
                    "yandex_station",
                    "send_command",
                    reject,
                    supports_response=integration.SupportsResponse.OPTIONAL,
                )
                if error_type is Unauthorized:
                    with self.assertRaises(Unauthorized):
                        await asyncio.wait_for(self.announce(), 1)
                else:
                    result = await asyncio.wait_for(self.announce(), 1)
                    self.assertEqual(
                        result,
                        {"status": "not_delivered", "reason": "ServiceValidationError"},
                    )
                self.assertEqual(self.volumes(), [0.4, 0.2])
                self.assertFalse(self.manager.playback_lock.locked())
                self.assertFalse(self.manager.services.pending)

    async def test_owner_permissions_match_actual_media_fallback_semantics(
        self,
    ) -> None:
        player = "media_player.room_facade"
        private_owner = "media_player.private_owner"
        public_owner = "media_player.public_owner"
        self.manager.config["rooms"]["spalnia"]["playback_entities"] = [BEDROOM, player]
        self.hass.states.async_set(private_owner, "playing")
        self.hass.states.async_set(public_owner, "playing")
        permission_check = Mock(
            side_effect=lambda entity, permission: (
                not (entity == private_owner and permission == POLICY_READ)
            )
        )
        self.hass.auth = SimpleNamespace(
            async_get_user=AsyncMock(
                return_value=SimpleNamespace(
                    is_admin=False,
                    permissions=SimpleNamespace(check_entity=permission_check),
                )
            )
        )
        call = SimpleNamespace(
            data={
                "room": "spalnia",
                "message": "Проверка",
                "condition_entity": PROBLEM,
                "condition_state": "on",
                "condition_last_changed": self.hass.states.get(
                    PROBLEM
                ).last_changed.isoformat(),
            },
            context=Context(user_id="restricted"),
        )
        for attributes, denied, volume in (
            ({"paired_player_entity_id": private_owner}, True, None),
            (
                {
                    "media_control_entity_id": None,
                    "paired_player_entity_id": private_owner,
                },
                False,
                0.4,
            ),
            (
                {
                    "media_control_entity_id": public_owner,
                    "paired_player_entity_id": private_owner,
                },
                False,
                0.6,
            ),
            (None, False, 0.4),
        ):
            with self.subTest(attributes=attributes):
                self.fixture.calls.clear()
                permission_check.reset_mock()
                if attributes is None:
                    self.hass.states.async_remove(player)
                else:
                    self.hass.states.async_set(player, "playing", attributes)
                if denied:
                    with self.assertRaises(Unauthorized) as error:
                        await self.controller.announce(call)
                    self.assertEqual(error.exception.entity_id, private_owner)
                    self.assertEqual(self.fixture.calls, [])
                else:
                    self.assertEqual(
                        (await self.controller.announce(call))["status"], "completed"
                    )
                    self.assertEqual(self.volumes(), [volume, 0.2])
                    self.assertNotIn(
                        private_owner,
                        [record.args[0] for record in permission_check.call_args_list],
                    )
