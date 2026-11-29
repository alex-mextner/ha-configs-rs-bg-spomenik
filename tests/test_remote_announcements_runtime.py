"""Bounded HA runtime tests; services and cloud synthesis are external boundaries."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import yaml
from homeassistant import loader
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import (
    Context,
    HomeAssistant,
    SupportsResponse,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import frame, restore_state
from homeassistant.helpers.script import Script

from custom_components import remote_announcements as integration
from custom_components.remote_announcements.providers import ProviderNotReadyError

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = yaml.safe_load((ROOT / "packages/remote_announcements.yaml").read_text())
CONFIG = integration.CONFIG_SCHEMA(PACKAGE)[integration.DOMAIN]
ROUTE_ATTRIBUTES = {
    "initialized": True,
    **PACKAGE["homeassistant"]["customize"][CONFIG["target_entity"]],
}


class RuntimeFixture(unittest.IsolatedAsyncioTestCase):
    """Shared HA/service harness; test cases stay in the maintained test module."""

    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        loader.async_setup(self.hass)
        frame.async_setup(self.hass)
        self.hass.config.skip_pip = True
        self.hass.config_entries = ConfigEntries(self.hass, {})
        dr.async_setup(self.hass)
        await dr.async_load(self.hass, load_empty=True)
        await er.async_load(self.hass, load_empty=True)
        await restore_state.async_load(self.hass, load_empty=True)
        self.manager = integration.Manager(self.hass, CONFIG.copy())
        self.calls = []
        self.manual_volume = None
        self.fail_speech = False
        self.fail_pause_ack = False
        self.replace_content = False
        self.change_during_restore = False
        self.volume_sequence = []
        self.missing_speech_events = False
        self.hold_ack = {}
        self.ack_started = {}
        self.hold_restore_ack = None
        self.speech_started = []
        self.ignore_cancellation = False
        self.speech_gate = None
        self.entity = CONFIG["yandex_entity"]
        self.hass.states.async_set(CONFIG["target_entity"], "tv", ROUTE_ATTRIBUTES)
        self.hass.states.async_set(CONFIG["backend_entity"], "Яндекс")
        registry = er.async_get(self.hass)
        entry = registry.async_get_or_create(
            "media_player",
            "yandex_station",
            "fixture-mini",
            suggested_object_id=self.entity.split(".", 1)[1],
        )
        registry.async_update_entity(entry.entity_id, area_id=CONFIG["area"])
        self.hass.states.async_set(
            self.entity,
            "playing",
            {
                "volume_level": 0.2,
                "is_volume_muted": False,
                "media_content_id": "original-track",
                "alice_state": "IDLE",
            },
        )

        async def generate(_text) -> tuple[bytes, float]:
            return b"fixture-prepared-audio", 0.01

        await self.manager.cache.prepare(generate)
        self.manager.settings = {
            "dialogs": {
                "skill_id": "11111111-1111-1111-1111-111111111111",
                "sounds": {
                    clip.key: "22222222-2222-2222-2222-222222222222"
                    for clip in self.manager.cache.clips.values()
                },
            }
        }

        for service in (
            "volume_set",
            "volume_mute",
            "media_pause",
            "media_play",
            "play_media",
        ):
            self.hass.services.async_register("media_player", service, self.media)
        self.hass.services.async_register(
            "yandex_station",
            "send_command",
            self.native,
            supports_response=SupportsResponse.OPTIONAL,
        )

    def apply_volume(self, attrs, volume) -> None:
        attrs["volume_level"] = volume
        attrs["is_volume_muted"] = volume == 0
        if self.change_during_restore and volume == 0.2:
            attrs["volume_level"] = 0.8
            attrs["is_volume_muted"] = False

    async def simulate_speech(self, entity, value, attrs) -> bool:
        if self.speech_gate is not None:
            await self.speech_gate.wait()
        self.speech_started.append(entity)
        if self.fail_speech:
            message = "simulated transport failure"
            raise RuntimeError(message)
        if self.missing_speech_events:
            return False
        attrs["alice_state"] = "SPEAKING"
        self.hass.states.async_set(entity, value, attrs)
        await asyncio.sleep(0)
        for level in self.volume_sequence:
            attrs["volume_level"] = level
            self.hass.states.async_set(entity, value, attrs)
            await asyncio.sleep(0)
        attrs["alice_state"] = "IDLE"
        if self.manual_volume is not None:
            attrs["volume_level"] = self.manual_volume
        if self.replace_content:
            attrs["media_content_id"] = "new-user-track"
        return True

    async def acknowledge(self, call) -> None:
        hold = self.hold_ack.get(call.service)
        if call.service == "volume_set" and call.data["volume_level"] == 0.2:
            hold = self.hold_restore_ack or hold
        if hold:
            self.ack_started.setdefault(call.service, asyncio.Event()).set()
            while not hold.is_set():
                try:
                    await hold.wait()
                except asyncio.CancelledError:
                    if not self.ignore_cancellation:
                        raise

    async def media(self, call) -> None:
        self.calls.append((call.service, dict(call.data)))
        entity = call.data["entity_id"]
        state = self.hass.states.get(entity)
        attrs, value = dict(state.attributes), state.state
        if call.service == "volume_set":
            self.apply_volume(attrs, call.data["volume_level"])
        elif call.service == "volume_mute":
            attrs["is_volume_muted"] = call.data["is_volume_muted"]
        elif call.service == "media_pause":
            value = "paused"
            if self.fail_pause_ack:
                self.hass.states.async_set(entity, value, attrs)
                message = "simulated lost pause acknowledgement"
                raise TimeoutError(message)
        elif call.service == "media_play":
            value = "playing"
        elif call.service == "play_media" and not await self.simulate_speech(
            entity, value, attrs
        ):
            return
        self.hass.states.async_set(entity, value, attrs)
        await self.acknowledge(call)

    async def native(self, call) -> dict[str, str]:
        self.calls.append((call.service, dict(call.data)))
        entity = call.data["entity_id"]
        state = self.hass.states.get(entity)
        attrs, value = dict(state.attributes), state.state
        if await self.simulate_speech(entity, value, attrs):
            self.hass.states.async_set(entity, value, attrs)
        await self.acknowledge(call)
        return {"status": "SUCCESS"}

    async def asyncTearDown(self) -> None:
        await self.manager.queue.stop()
        await self.hass.async_stop(force=True)
        self.temp.cleanup()

    def music_script(self, owner: str, output: str) -> Script:
        self.hass.states.async_set(
            "sensor.remote_announcements", "ready", self.manager.public_status
        )

        async def route(_call) -> dict:
            return {
                "entity_id": output,
                "speaker_entity_id": output,
                "owner": owner,
                "speaker_backend": "yandex",
            }

        async def no_op(_call) -> None:
            pass

        self.hass.services.async_register(
            "script",
            "music_remote_resolve",
            route,
            supports_response=SupportsResponse.ONLY,
        )
        self.hass.services.async_register("input_text", "set_value", no_op)
        self.manager.register_volume_service()
        music = yaml.safe_load((ROOT / "packages/music_remote.yaml").read_text())
        return Script(
            self.hass,
            cv.SCRIPT_SCHEMA(music["script"]["music_remote_command"]["sequence"]),
            "Music command fixture",
            "script",
        )

    async def check_absolute_digit_during_label(
        self, *, playing: bool, owner: str = "speaker", other_output: bool = False
    ) -> None:
        desired = 0.6 if playing else 0.4
        output = "media_player.other_output" if other_output else self.entity
        attrs = dict(
            self.hass.states.get(self.entity).attributes,
            volume_level=0.8,
            supported_features=4,
        )
        self.hass.states.async_set(
            self.entity, "playing" if playing else "paused", attrs
        )
        if other_output:
            self.hass.states.async_set(
                output, "idle", dict(attrs, volume_level=desired)
            )
        script = self.music_script(owner, output)

        async def digit_during_native(call) -> dict[str, str]:
            await script.async_run(
                {"command": "volume_set", "volume_level": desired}, context=Context()
            )
            return await self.native(call)

        self.hass.services.async_register(
            "yandex_station",
            "send_command",
            digit_during_native,
            supports_response=SupportsResponse.OPTIONAL,
        )
        self.hass.states.async_set(
            CONFIG["target_entity"], "chromecast", ROUTE_ATTRIBUTES
        )
        await self.manager.announce("chromecast")
        speaker_levels = [
            d["volume_level"]
            for n, d in self.calls
            if n == "volume_set" and d["entity_id"] == self.entity
        ]
        self.assertEqual(speaker_levels, [desired, 0.8] if other_output else [desired])
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"],
            0.8 if other_output else desired,
        )
        if other_output:
            self.assertIn(
                ("volume_set", {"entity_id": output, "volume_level": desired}),
                self.calls,
            )

    async def start_delayed_restore(self, *, muted: bool = True) -> dict:
        attrs = dict(
            self.hass.states.get(self.entity).attributes,
            volume_level=0.8,
            is_volume_muted=muted,
            supported_features=4,
        )
        self.hass.states.async_set(self.entity, "paused", attrs)

        async def delayed(call) -> None:
            if self.calls:
                self.calls.append((call.service, dict(call.data)))
                return
            await self.media(call)

        self.hass.services.async_register("media_player", "volume_set", delayed)
        with (
            patch.object(integration, "ATTEMPT_BUDGET", 0.1),
            patch.object(integration, "RECOVERY_RESERVE", 0.06),
        ):
            await self.manager.announce("tv")
        self.assertEqual(
            [n for n, _ in self.calls], ["volume_set", "send_command", "volume_set"]
        )
        return attrs

    async def check_digit_before_old_echo(
        self, *, muted: bool, lost_ack: bool = False
    ) -> None:
        attrs = await self.start_delayed_restore(muted=muted)
        if lost_ack:

            async def manual_ack_lost(call) -> None:
                self.calls.append((call.service, dict(call.data)))
                message = "manual-volume-ack-lost"
                raise RuntimeError(message)

            self.hass.services.async_register(
                "media_player", "volume_set", manual_ack_lost
            )
        script = self.music_script("speaker", self.entity)
        entered = asyncio.Event()
        handoff = self.manager.handoff_volume

        async def heard(*args: object) -> bool:
            entered.set()
            return await handoff(*args)

        with patch.object(self.manager, "handoff_volume", heard):
            command = asyncio.create_task(
                script.async_run(
                    {"command": "volume_set", "volume_level": 0.4}, context=Context()
                )
            )
            await asyncio.wait_for(entered.wait(), 0.5)
            self.assertEqual(len(self.calls), 3)
            self.hass.states.async_set(
                self.entity, "paused", {**attrs, "is_volume_muted": False}
            )
            if lost_ack:
                with self.assertRaisesRegex(RuntimeError, "manual-volume-ack-lost"):
                    await asyncio.wait_for(command, 0.5)
            else:
                await asyncio.wait_for(command, 0.5)
        if pending := self.manager.pending_remutes.get(self.entity):
            await asyncio.gather(pending[1], return_exceptions=True)
        levels = [d["volume_level"] for n, d in self.calls if n == "volume_set"]
        self.assertEqual(levels, [0.4, 0.8, 0.4])
        self.assertNotIn("volume_mute", [n for n, _ in self.calls])
        with self.assertRaisesRegex(
            ProviderNotReadyError, "^yandex_volume_recovery_pending$"
        ):
            await self.manager.announce("tv")
        self.hass.states.async_set(
            self.entity,
            "paused",
            {**attrs, "volume_level": 0.4, "is_volume_muted": False},
        )
        await self.manager.announce("tv")
        self.assertEqual(
            [d["volume_level"] for n, d in self.calls if n == "volume_set"], levels
        )
        self.assertEqual([name for name, _ in self.calls].count("send_command"), 2)
        self.assertEqual(self.manager.status, "ready")

    async def check_digit_preempts_scheduled_label_level(
        self, selected: float, *, muted: bool = True, source: str = "digit"
    ) -> None:
        attrs = dict(
            self.hass.states.get(self.entity).attributes,
            volume_level=0.8,
            is_volume_muted=muted,
            supported_features=4,
        )
        self.hass.states.async_set(self.entity, "paused", attrs)
        script = self.music_script("speaker", self.entity)
        scheduled, release = asyncio.Event(), asyncio.Event()
        create_task = asyncio.create_task

        def schedule(coro, **kwargs: object) -> asyncio.Task:
            # Delay only the first actual ServiceCalls.invoke task before it runs.
            if (
                kwargs.get("name") != "remote-announcement:media_player.volume_set"
                or scheduled.is_set()
            ):
                return create_task(coro, **kwargs)
            scheduled.set()

            async def after_digit() -> bool:
                await release.wait()
                return await coro

            return create_task(after_digit(), **kwargs)

        with patch.object(asyncio, "create_task", schedule):
            label = create_task(self.manager.announce("tv"))
            try:
                await asyncio.wait_for(scheduled.wait(), 0.5)
                playback = self.manager.active_label
                self.assertFalse(self.calls)
                if source == "digit":
                    await script.async_run(
                        {"command": "volume_set", "volume_level": selected},
                        context=Context(),
                    )
                elif source == "relative":

                    async def volume_up(call) -> None:
                        self.calls.append((call.service, dict(call.data)))
                        self.hass.states.async_set(
                            self.entity, "paused", {**attrs, "volume_level": selected}
                        )

                    self.hass.services.async_register(
                        "media_player", "volume_up", volume_up
                    )
                    await self.hass.services.async_call(
                        "media_player",
                        "volume_up",
                        {"entity_id": self.entity},
                        blocking=True,
                    )
                else:
                    self.hass.states.async_set(
                        self.entity, "paused", {**attrs, "volume_level": selected}
                    )
            finally:
                release.set()
                await asyncio.wait_for(label, 0.8)
        self.assertEqual(
            [d["volume_level"] for n, d in self.calls if n == "volume_set"],
            [selected] if source == "digit" and (muted or selected != 0.8) else [],
        )
        self.assertNotIn("volume_mute", [n for n, _ in self.calls])
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], selected
        )
        self.assertEqual(
            [n for n, _ in self.calls].count("send_command"), int(selected == 0.4)
        )
        self.assertFalse(playback.raised)
        self.assertFalse(self.manager.volume_recovery)

    async def check_coalesced_manual_choice(self, *, after_restore: bool) -> None:
        with (
            patch.object(integration, "ATTEMPT_BUDGET", 0.2),
            patch.object(integration, "RECOVERY_RESERVE", 0.08),
            patch.object(integration, "REMUTE_GRACE", 0.02),
            patch.object(self.manager.services, "limit", 0.02),
        ):
            if after_restore:
                await self.start_delayed_restore(muted=False)
                selected = 0.4
            else:
                await self.unobserved_initial()
                selected = 0.8

            async def no_state_change(call) -> None:
                self.calls.append((call.service, dict(call.data)))

            self.hass.services.async_register(
                "media_player", "volume_set", no_state_change
            )
            await self.music_script("speaker", self.entity).async_run(
                {"command": "volume_set", "volume_level": selected}, context=Context()
            )
            with self.assertRaisesRegex(ProviderNotReadyError, "recovery_pending"):
                await self.manager.announce("tv")
            await asyncio.sleep(0.25)
            self.hass.services.async_register("media_player", "volume_set", self.media)
            await self.manager.announce("tv")

        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], selected
        )
        self.assertFalse(self.manager.volume_recovery)
        self.assertEqual(len(self.speech_started), 2 if after_restore else 1)

    async def check_human_echo_before_initial(self, *, explicit_digit=False) -> None:
        attrs = dict(
            self.hass.states.get(self.entity).attributes,
            volume_level=0.8,
            is_volume_muted=False,
            supported_features=1028,
        )
        self.hass.states.async_set(self.entity, "paused", attrs)
        self.manager.register_volume_service()
        injected = False

        async def human_volume_up(call) -> None:
            self.calls.append((call.service, dict(call.data)))

        async def publish_queued_changes(call) -> None:
            nonlocal injected
            if not injected and call.data["volume_level"] == 0.4:
                injected = True
                self.calls.append((call.service, dict(call.data)))
                self.hass.states.async_set(
                    self.entity, "paused", {**attrs, "volume_level": 0.9}
                )
                await asyncio.sleep(0)
                if explicit_digit:
                    await self.hass.services.async_call(
                        integration.DOMAIN,
                        "adopt_label_volume",
                        {"entity_id": self.entity, "volume_level": 0.4},
                        blocking=True,
                        return_response=True,
                    )
                self.hass.states.async_set(
                    self.entity, "paused", {**attrs, "volume_level": 0.4}
                )
                await asyncio.sleep(0)
                return
            await self.media(call)

        self.hass.services.async_register("media_player", "volume_up", human_volume_up)
        self.hass.services.async_register(
            "media_player", "volume_set", publish_queued_changes
        )
        await self.music_script("speaker", self.entity).async_run(
            {"command": "volume_up"}, context=Context()
        )
        await self.manager.announce("tv")

        expected = 0.4 if explicit_digit else 0.9
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], expected
        )
        self.assertFalse(self.manager.volume_recovery)
        self.assertEqual(self.speech_started, [self.entity] if explicit_digit else [])
        self.assertEqual(
            self.manager.status, "ready" if explicit_digit else "superseded"
        )

    async def unobserved_initial(
        self, *, muted: bool = False, playing: bool = False, target: str = "tv"
    ) -> dict:
        attrs = dict(
            self.hass.states.get(self.entity).attributes,
            volume_level=0.8,
            is_volume_muted=muted,
            supported_features=4,
        )
        self.hass.states.async_set(
            self.entity, "playing" if playing else "paused", attrs
        )

        async def delayed(call) -> None:
            self.calls.append((call.service, dict(call.data)))

        self.hass.services.async_register("media_player", "volume_set", delayed)
        with (
            patch.object(integration, "ATTEMPT_BUDGET", 0.12),
            patch.object(integration, "RECOVERY_RESERVE", 0.04),
        ):
            await self.manager.announce(target)
        self.assertEqual([n for n, _ in self.calls], ["volume_set"])
        self.assertEqual(self.speech_started, [])
        self.hass.services.async_register("media_player", "volume_set", self.media)
        return attrs

    async def check_expired_initial_handoff(
        self, attrs: dict, *, before_native_guard: bool = False
    ) -> None:
        """Expire the original window between scheduling and native admission."""
        prior = self.manager.late_initials[self.entity]
        applied = prior.applied
        now = [time.monotonic()]
        prior.cleanup_deadline = now[0] + 1
        original_deadline = prior.cleanup_deadline
        clock = SimpleNamespace(monotonic=lambda: now[0], time=time.time)
        start_recovery = self.manager.start_recovery
        create_task = asyncio.create_task

        def schedule(playback, *, initial=False) -> asyncio.Task[None]:
            task = start_recovery(playback, initial=initial)
            if not before_native_guard:
                now[0] = original_deadline + 1
            return task

        def create(coro, *, name=None, **kwargs: Any) -> asyncio.Task:
            if (
                before_native_guard
                and name == "remote-announcement:media_player.volume_set"
            ):
                # ServiceCalls has computed a positive budget, but invoke has
                # not run its admission guard or dispatched the native service.
                now[0] = original_deadline + 1
            return create_task(coro, name=name, **kwargs)

        with (
            patch.object(integration, "time", clock),
            patch("custom_components.remote_announcements.service_calls.time", clock),
        ):
            with (
                patch.object(self.manager, "start_recovery", schedule),
                patch.object(asyncio, "create_task", create),
            ):
                self.hass.states.async_set(
                    self.entity,
                    "paused",
                    {**attrs, "volume_level": applied, "is_volume_muted": False},
                )
                await self.hass.async_block_till_done(wait_background_tasks=True)

            self.assertEqual(
                [
                    data["volume_level"]
                    for name, data in self.calls
                    if name == "volume_set"
                ],
                [applied],
            )
            self.assertIs(self.manager.late_initials.get(self.entity), prior)
            self.assertEqual(prior.cleanup_deadline, original_deadline)
            self.assertFalse(self.manager.pending_remutes)
            self.assertFalse(self.manager.volume_recovery)

            # This real new request may initiate cleanup with a full budget.
            with self.assertRaisesRegex(ProviderNotReadyError, "recovery_pending"):
                await self.manager.announce("tv")
            self.assertEqual(
                prior.cleanup_deadline, now[0] + integration.ATTEMPT_BUDGET
            )
            await self.hass.async_block_till_done(wait_background_tasks=True)
            self.assertEqual(
                self.hass.states.get(self.entity).attributes["volume_level"], 0.8
            )
            self.assertEqual(
                self.hass.states.get(self.entity).attributes["is_volume_muted"],
                attrs["is_volume_muted"],
            )
            self.assertFalse(self.manager.late_initials)
            self.assertFalse(self.manager.volume_recovery)

            await self.manager.announce("tv")
            self.assertEqual(
                [
                    data["volume_level"]
                    for name, data in self.calls
                    if name == "volume_set"
                ],
                [applied, 0.8, 0.4, 0.8],
            )
            self.assertEqual(len(self.speech_started), 1)

    async def check_human_volume_at_restore_handoff(
        self, *, explicit_digit: bool = False, human_muted: bool = False
    ) -> None:
        """Report the queued human level after the speech observer unsubscribes."""
        restore = self.manager.restore_playback
        snapshots = []

        async def report_before_restore(playback, **kwargs: Any) -> dict[str, Any]:
            self.assertFalse(playback.override_observed)
            state = self.hass.states.get(self.entity)
            self.hass.states.async_set(
                self.entity,
                state.state,
                {
                    **state.attributes,
                    "volume_level": 0.9,
                    "is_volume_muted": human_muted,
                },
            )
            await asyncio.sleep(0)
            # The old observer really is gone; recovery must sample this state.
            self.assertFalse(playback.initial_preempted)
            snapshots.append(playback)
            return await restore(playback, **kwargs)

        with patch.object(self.manager, "restore_playback", report_before_restore):
            attrs = await self.unobserved_initial()
        if explicit_digit:
            await self.music_script("speaker", self.entity).async_run(
                {"command": "volume_set", "volume_level": 0.4}, context=Context()
            )
        self.hass.states.async_set(
            self.entity,
            "paused",
            {**attrs, "volume_level": 0.4, "is_volume_muted": False},
        )
        await self.hass.async_block_till_done(wait_background_tasks=True)
        expected = 0.4 if explicit_digit else 0.9
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], expected
        )
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["is_volume_muted"],
            human_muted and not explicit_digit,
        )
        self.assertEqual(
            [data["volume_level"] for name, data in self.calls if name == "volume_set"],
            [0.4, expected],
        )
        self.assertEqual(snapshots[0].old_content, "original-track")
        self.assertFalse(snapshots[0].paused)
        self.assertFalse(self.manager.late_initials)
        self.assertFalse(self.manager.volume_recovery)

    async def check_close_restores_active_label(
        self, *, playing: bool, restore_expected: bool = True
    ) -> None:
        applied = 0.6 if playing else 0.4
        target = "chromecast" if playing else "tv"
        attrs = dict(
            self.hass.states.get(self.entity).attributes,
            volume_level=0.8,
            is_volume_muted=False,
        )
        self.hass.states.async_set(
            self.entity, "playing" if playing else "paused", attrs
        )
        release = self.hold_ack["volume_set"] = asyncio.Event()
        started = self.ack_started["volume_set"] = asyncio.Event()
        self.manager.queue.debounce = 0
        self.hass.states.async_set(CONFIG["target_entity"], target, ROUTE_ATTRIBUTES)
        self.manager.queue.submit(target)
        closing = None
        try:
            await asyncio.wait_for(started.wait(), 0.5)
            await asyncio.sleep(0)
            playback = self.manager.active_label
            assert playback is not None
            self.assertTrue(playback.override_observed)
            self.assertEqual(
                self.hass.states.get(self.entity).attributes["volume_level"],
                applied,
            )
            closing = asyncio.create_task(self.manager.close())
            await asyncio.sleep(0)
            self.assertTrue(self.manager.closing)
        finally:
            release.set()
            if closing is not None:
                await asyncio.wait_for(closing, 0.5)
            else:
                await self.manager.queue.drain()
        self.assertEqual(
            [data["volume_level"] for name, data in self.calls if name == "volume_set"],
            [applied, 0.8] if restore_expected else [applied],
        )
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"],
            0.8 if restore_expected else applied,
        )
        self.assertEqual(self.speech_started, [])

    async def check_expired_native_restore_yields(self, *, human: bool) -> None:
        playback = self.manager.playback("yandex", self.entity)
        await self.manager.prepare_playback(playback)
        self.assertTrue(playback.raised)
        before = self.manager.status, dict(self.manager.public_status)
        before_calls = list(self.calls)
        now = [time.monotonic()]
        clock = SimpleNamespace(monotonic=lambda: now[0], time=time.time)
        dispatch = self.manager.services.call
        sampled = []
        guarded = []

        async def changed_before_admission(service, data, **kwargs: Any) -> bool:
            if (
                service == ("media_player", "volume_set")
                and data["volume_level"] == playback.old_volume
            ):
                guard = kwargs["guard"]
                deadline = kwargs["deadline"]
                sampled.append((now[0], deadline))

                def change_before_guard() -> bool:
                    if human:
                        state = self.hass.states.get(self.entity)
                        self.hass.states.async_set(
                            self.entity,
                            state.state,
                            {**state.attributes, "volume_level": 0.9},
                        )
                    else:
                        self.manager.closing = True
                    now[0] = deadline + 1
                    guarded.append(deadline)
                    return guard()

                kwargs["guard"] = change_before_guard
            return await dispatch(service, data, **kwargs)

        with (
            patch.object(integration, "time", clock),
            patch("custom_components.remote_announcements.service_calls.time", clock),
            patch.object(self.manager.services, "call", changed_before_admission),
        ):
            await self.manager.restore_volume(playback, background=not human)

        self.assertEqual(len(guarded), 1)
        self.assertEqual(len(sampled), 1)
        self.assertLess(*sampled[0])
        self.assertEqual(self.calls, before_calls)
        self.assertFalse(playback.recovery_failed)
        self.assertIsNone(playback.recovery_reason)
        self.assertEqual((self.manager.status, self.manager.public_status), before)
        self.assertFalse(self.manager.volume_recovery)
        self.assertFalse(self.manager.late_initials)
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"],
            0.9 if human else playback.applied,
        )

    async def check_unsent_remute(self, *, expired: bool) -> None:
        state = self.hass.states.get(self.entity)
        attrs = {**state.attributes, "volume_level": 0.8, "is_volume_muted": True}
        self.hass.states.async_set(self.entity, "paused", attrs)

        dispatch = self.manager.call

        async def change_at_dispatch(
            service: str, entity: str, **kwargs: object
        ) -> bool:
            if service == "volume_mute":
                if expired:
                    kwargs["deadline"] = 0
                else:
                    self.hass.states.async_set(entity, "unavailable", {})
            return await dispatch(service, entity, **kwargs)

        with (
            patch.object(self.manager, "call", change_at_dispatch),
            patch.object(integration, "REMUTE_GRACE", 0.05),
            patch.object(integration, "ATTEMPT_BUDGET", 0.15),
            patch.object(integration, "RECOVERY_RESERVE", 0.08),
        ):
            await self.manager.announce("tv")
            if pending := self.manager.pending_remutes.get(self.entity):
                await asyncio.gather(pending[1], return_exceptions=True)
        self.assertEqual(
            [n for n, _ in self.calls], ["volume_set", "send_command", "volume_set"]
        )
        self.hass.services.async_register("media_player", "volume_set", self.media)
        self.hass.states.async_set(
            self.entity,
            "paused",
            {**attrs, "volume_level": 0.4, "is_volume_muted": False},
        )
        with self.assertRaisesRegex(
            ProviderNotReadyError, "^yandex_volume_recovery_pending$"
        ):
            await self.manager.announce("tv")
        self.assertEqual(len(self.calls), 3)
        # Only the accepted volume command can echo. No mute was dispatched.
        self.hass.states.async_set(
            self.entity, "paused", {**attrs, "is_volume_muted": False}
        )
        await self.manager.announce("tv")
        self.assertEqual(
            [d["volume_level"] for n, d in self.calls if n == "volume_set"],
            [0.4, 0.8, 0.4, 0.8],
        )
        self.assertFalse(
            self.hass.states.get(self.entity).attributes["is_volume_muted"]
        )

    async def track_target_lease(
        self, *, lease: float | None, initialized: bool = True
    ) -> None:
        self.hass.states.async_set(
            CONFIG["target_entity"],
            "chromecast",
            {"initialized": initialized, "lease_until": lease},
        )
        await self.hass.async_block_till_done()
        self.manager.gate.changed("chromecast")
        unsubscribe = integration.async_track_state_change_event(
            self.hass, [CONFIG["target_entity"]], self.manager.target_changed
        )
        self.addCleanup(unsubscribe)

    def prepare_aisis_native_volume(self, volume: float, *, muted: bool = False) -> str:
        """Publish studio playback while the living-room speaker is paused."""
        room_speaker = self.hass.states.get(self.entity)
        self.hass.states.async_set(self.entity, "paused", room_speaker.attributes)
        entity = CONFIG["aisis_entity"]
        self.hass.states.async_set(CONFIG["backend_entity"], "AISIS")
        self.hass.states.async_set(CONFIG["aisis_connected_entity"], "on")
        attributes = {
            "volume_level": volume,
            "media_content_id": "aisis-original-track",
        }
        if muted:
            attributes["is_volume_muted"] = True
        self.hass.states.async_set(entity, "playing", attributes)
        self.manager.settings["aisis"] = {
            "ready": True,
            "keys": [clip.key for clip in self.manager.cache.clips.values()],
        }
        self.aisis_native_levels = []
        self.aisis_restore_ack_only = False
        self.aisis_restore_requested = asyncio.Event()

        async def volume_set(call) -> None:
            self.calls.append((call.service, dict(call.data)))
            self.assertEqual(call.data["entity_id"], entity)
            # Literal supported native levels, not an acknowledgement-only fake.
            level = {0.0: 0, 0.1: 1, 0.4: 4, 0.8: 8}[call.data["volume_level"]]
            self.aisis_native_levels.append(level)
            if level == 0 and self.aisis_restore_ack_only:
                self.aisis_restore_requested.set()
                return
            state = self.hass.states.get(entity)
            self.hass.states.async_set(
                entity, state.state, {**state.attributes, "volume_level": level / 10}
            )

        async def speak(call) -> None:
            self.calls.append(("speak", dict(call.data)))
            if self.manual_volume is not None:
                state = self.hass.states.get(entity)
                self.hass.states.async_set(
                    entity,
                    state.state,
                    {**state.attributes, "volume_level": self.manual_volume},
                )
                await asyncio.sleep(0)

        self.hass.services.async_register("media_player", "volume_set", volume_set)
        self.hass.services.async_register("aisis_speaker", "speak", speak)
        return entity
