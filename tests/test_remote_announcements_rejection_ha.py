"""Exercise quiet rejection transport and recovery in the real HA runtime."""

from __future__ import annotations

import asyncio
import importlib.util
import time
import unittest
from contextlib import suppress
from pathlib import Path
from typing import Any
from unittest.mock import patch

from homeassistant.core import SupportsResponse

from custom_components import remote_announcements as integration
from custom_components.remote_announcements import rejection
from custom_components.remote_announcements.providers import ProviderNotReadyError


class RejectionRuntimeTests(unittest.IsolatedAsyncioTestCase):
    """Use real state/events/manager; only physical speaker services are simulated."""

    async def asyncSetUp(self) -> None:
        # Keep this fixture available under both unittest and pytest importlib mode.
        spec = importlib.util.spec_from_file_location(
            "remote_announcement_fixture",
            Path(__file__).with_name("test_remote_announcements_ha.py"),
        )
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        self.config = helper.CONFIG
        self.fixture = helper.RuntimeTests()
        await self.fixture.asyncSetUp()
        self.manager = self.fixture.manager
        self.hass = self.fixture.hass
        self.entity = self.fixture.entity
        self.echo_handles: list[asyncio.TimerHandle] = []
        self.device_volume = self.hass.states.get(self.entity).attributes[
            "volume_level"
        ]
        self.native_device_volumes: list[float] = []

    async def asyncTearDown(self) -> None:
        for handle in self.echo_handles:
            handle.cancel()
        await self.manager.rejections.stop(0.1)
        await self.fixture.asyncTearDown()

    async def reject(self, press_id="press:1") -> None:
        self.manager.rejections.submit("device_off", press_id)
        await self.manager.rejections.drain()

    def publish_volume(self, level: float) -> None:
        """Publish the speaker's volume to Home Assistant the way its state push does."""
        state = self.hass.states.get(self.entity)
        self.hass.states.async_set(
            self.entity,
            state.state,
            {**state.attributes, "volume_level": level, "is_volume_muted": level == 0},
        )

    def lag_volume_feedback(self, delay) -> None:
        """
        Model Yandex local mode: the speaker obeys at once, Home Assistant follows.

        `device_volume` is the level the speaker really plays at. Home Assistant
        learns each commanded level `delay` seconds later: a number, None for
        never, or a function of the level. A cue is therefore audible at the
        device's real level regardless of what the Home Assistant state claims.
        """
        loop = asyncio.get_running_loop()
        original_native = self.fixture.native

        async def volume_set(call) -> None:
            self.fixture.calls.append((call.service, dict(call.data)))
            level = call.data["volume_level"]
            self.device_volume = level
            seconds = delay(level) if callable(delay) else delay
            if seconds == 0:
                self.publish_volume(level)
            elif seconds is not None:
                self.echo_handles.append(
                    loop.call_later(seconds, self.publish_volume, level)
                )

        async def native(call) -> dict[str, str]:
            self.native_device_volumes.append(self.device_volume)
            return await original_native(call)

        self.hass.services.async_register("media_player", "volume_set", volume_set)
        self.hass.services.async_register(
            "yandex_station",
            "send_command",
            native,
            supports_response=SupportsResponse.OPTIONAL,
        )

    def hold_lowering(
        self, *, human_after_apply: float | None = None
    ) -> tuple[asyncio.Event, asyncio.Event]:
        """Keep a physical lowering alive even after its caller cancels it."""
        release, started = asyncio.Event(), asyncio.Event()

        async def late_lowering(call) -> None:
            self.fixture.calls.append((call.service, dict(call.data)))
            level = call.data["volume_level"]
            if level == 0.1:
                started.set()
                while not release.is_set():
                    with suppress(asyncio.CancelledError):
                        await release.wait()
            self.device_volume = level
            self.publish_volume(level)
            if level == 0.1 and human_after_apply is not None:
                self.device_volume = human_after_apply
                self.publish_volume(human_after_apply)

        self.hass.services.async_register("media_player", "volume_set", late_lowering)
        return release, started

    def volume_commands(self) -> list[float]:
        return [
            data["volume_level"]
            for name, data in self.fixture.calls
            if name == "volume_set"
        ]

    def spoken_status(self) -> tuple[str, dict[str, Any]]:
        """Snapshot speech diagnostics independently of rejection feedback."""
        return self.manager.status, {
            key: value
            for key, value in self.manager.public_status.items()
            if not key.startswith("rejection_")
        }

    async def test_cue_preserves_spoken_status_and_controller_diagnostics(self) -> None:
        await self.manager.announce("tv")
        before = self.spoken_status()
        await self.reject()
        self.assertEqual(self.spoken_status(), before)
        self.assertEqual(
            self.manager.public_status["rejection_controller_budget_seconds"], 3.6
        )
        self.assertGreaterEqual(
            self.manager.public_status["rejection_controller_elapsed_ms"], 0
        )
        self.assertIsNone(self.manager.public_status["rejection_drop_reason"])
        self.assertIsNone(self.manager.public_status["rejection_recovery_reason"])

    async def test_provider_guards_preserve_fixed_rejection_reasons(self) -> None:
        self.hass.states.async_set(self.entity, "unavailable")
        await self.reject("missing-speaker")
        self.assertEqual(
            self.manager.public_status["rejection_drop_reason"],
            "selected_yandex_speaker_unavailable",
        )
        entity = self.config["aisis_entity"]
        self.hass.states.async_set(self.config["backend_entity"], "AISIS")
        self.hass.states.async_set(self.config["aisis_connected_entity"], "on")
        self.hass.states.async_set(entity, "idle", {"volume_level": 0.1})
        self.manager.aisis_volume_recovery[entity] = (0.4, 0.1)
        await self.reject("pending-recovery")
        self.assertEqual(
            self.manager.public_status["rejection_drop_reason"],
            "aisis_volume_recovery_pending",
        )
        self.assertEqual(self.fixture.calls, [])

    async def test_failed_cue_restore_reports_its_own_safe_reason(self) -> None:
        await self.manager.announce("tv")
        before = self.spoken_status()
        original_media = self.fixture.media

        async def fail_restore(call) -> None:
            if call.data["volume_level"] == 0.2:
                message = "private provider response must not enter public status"
                raise RuntimeError(message)
            await original_media(call)

        self.hass.services.async_register("media_player", "volume_set", fail_restore)
        await self.reject()
        self.assertEqual(self.spoken_status(), before)
        self.assertEqual(
            self.manager.public_status["rejection_status"], "recovery_unconfirmed"
        )
        self.assertEqual(
            self.manager.public_status["rejection_recovery_reason"], "RuntimeError"
        )
        self.assertEqual(self.manager.public_status["rejection_sent"], 1)
        self.assertEqual(self.manager.public_status["rejection_dropped"], 0)
        self.assertIsNone(self.manager.public_status["rejection_drop_reason"])
        self.assertNotIn("private provider response", str(self.manager.public_status))

    async def test_delivery_and_restore_failure_reports_recovery_unconfirmed(
        self,
    ) -> None:
        await self.manager.announce("tv")
        before = self.spoken_status()
        original_media = self.fixture.media

        async def reject_native(_call) -> dict[str, str]:
            return {"status": "ERROR"}

        async def fail_restore(call) -> None:
            if call.data["volume_level"] == 0.2:
                message = "restore acknowledgement failed"
                raise RuntimeError(message)
            await original_media(call)

        self.hass.services.async_register(
            "yandex_station",
            "send_command",
            reject_native,
            supports_response=SupportsResponse.OPTIONAL,
        )
        self.hass.services.async_register("media_player", "volume_set", fail_restore)
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.001):
            await self.reject()
        attrs = self.manager.public_status
        self.assertEqual(attrs["rejection_status"], "recovery_unconfirmed")
        self.assertEqual(
            attrs["rejection_drop_reason"], "yandex_native_response_rejected"
        )
        self.assertEqual(attrs["rejection_recovery_reason"], "RuntimeError")
        self.assertEqual(attrs["rejection_sent"], 0)
        self.assertEqual(attrs["rejection_dropped"], 1)
        self.assertEqual(self.spoken_status(), before)

    async def test_failed_delivery_with_pending_service_reports_recovery_unconfirmed(
        self,
    ) -> None:
        release = asyncio.Event()

        async def pending_native(_call) -> dict[str, str]:
            while not release.is_set():
                with suppress(asyncio.CancelledError):
                    await release.wait()
            return {"status": "SUCCESS"}

        self.hass.services.async_register(
            "yandex_station",
            "send_command",
            pending_native,
            supports_response=SupportsResponse.OPTIONAL,
        )
        try:
            with (
                patch.object(rejection, "CUE_BUDGET", 0.6),
                patch.object(rejection, "CUE_SETTLE_SECONDS", 0.1),
                patch.object(integration, "RECOVERY_RESERVE", 0.2),
            ):
                await self.reject()
            attrs = self.manager.public_status
            self.assertEqual(attrs["rejection_status"], "recovery_unconfirmed")
            self.assertEqual(attrs["rejection_drop_reason"], "ServiceTimeoutError")
            self.assertIsNone(attrs["rejection_recovery_reason"])
            self.assertEqual(attrs["rejection_pending_service_count"], 1)
            self.assertEqual(attrs["rejection_sent"], 0)
            self.assertEqual(attrs["rejection_dropped"], 1)
            self.assertTrue(self.manager.services.pending)

            # The next press is refused before touching the speaker; it must
            # not inherit the first cue's unfinished recovery outcome.
            calls_before = list(self.fixture.calls)
            pending_before = set(self.manager.services.pending)
            await self.reject("next-press-while-pending")
            self.assertEqual(attrs["rejection_status"], "not_delivered")
            self.assertEqual(
                attrs["rejection_drop_reason"], "speaker_service_recovery_pending"
            )
            self.assertIsNone(attrs["rejection_recovery_reason"])
            self.assertIsNone(attrs["rejection_pending_service_count"])
            self.assertIsNone(attrs["rejection_controller_elapsed_ms"])
            self.assertEqual(attrs["rejection_sent"], 0)
            self.assertEqual(attrs["rejection_dropped"], 2)
            self.assertEqual(self.fixture.calls, calls_before)
            self.assertEqual(self.manager.services.pending, pending_before)
        finally:
            release.set()
            await asyncio.wait_for(
                asyncio.gather(*self.manager.services.pending, return_exceptions=True),
                0.5,
            )

    async def test_fresh_cue_rejected_by_shutdown_reports_closed(self) -> None:
        self.manager.closing = True
        await self.reject()
        self.assertEqual(self.manager.public_status["rejection_drop_reason"], "closed")
        self.assertEqual(self.manager.public_status["rejection_sent"], 0)
        self.assertEqual(self.manager.public_status["rejection_dropped"], 1)
        self.assertEqual(self.fixture.calls, [])

    async def test_unconfirmed_aisis_cue_restore_keeps_guard_and_speech_status(
        self,
    ) -> None:
        await self.manager.announce("tv")
        before = self.spoken_status()
        entity = self.config["aisis_entity"]
        self.hass.states.async_set(self.config["backend_entity"], "AISIS")
        self.hass.states.async_set(self.config["aisis_connected_entity"], "on")
        self.hass.states.async_set(entity, "idle", {"volume_level": 0.4})
        original_media = self.fixture.media

        async def ignore_restore_readback(call) -> None:
            if call.data["volume_level"] == 0.4:
                return
            await original_media(call)

        async def native_sound(_call) -> None:
            return

        self.hass.services.async_register(
            "media_player", "volume_set", ignore_restore_readback
        )
        self.hass.services.async_register(
            "aisis_speaker", "send_directive", native_sound
        )
        with (
            patch.object(rejection, "CUE_BUDGET", 0.4),
            patch.object(rejection, "CUE_SETTLE_SECONDS", 0.001),
            patch.object(integration, "RECOVERY_RESERVE", 0.2),
        ):
            await self.reject("unconfirmed-restore")
        self.assertEqual(self.spoken_status(), before)
        self.assertEqual(self.manager.aisis_volume_recovery[entity], (0.4, 0.1))
        self.assertEqual(
            self.manager.public_status["rejection_status"], "recovery_unconfirmed"
        )
        self.assertEqual(
            self.manager.public_status["rejection_recovery_reason"],
            "aisis_volume_recovery_unconfirmed",
        )
        await self.reject("still-pending")
        self.assertEqual(
            self.manager.public_status["rejection_drop_reason"],
            "aisis_volume_recovery_pending",
        )
        self.assertIsNone(self.manager.public_status["rejection_recovery_reason"])
        self.assertIsNone(self.manager.public_status["rejection_controller_elapsed_ms"])
        self.assertEqual(self.spoken_status(), before)

    async def test_native_cue_is_quiet_and_preserves_playing_music_and_volume(
        self,
    ) -> None:
        await self.reject()
        calls = self.fixture.calls
        self.assertEqual(
            [name for name, _ in calls], ["volume_set", "send_command", "volume_set"]
        )
        self.assertEqual(calls[0][1]["volume_level"], 0.1)
        self.assertEqual(calls[-1][1]["volume_level"], 0.2)
        slot = calls[1][1]["serverActionEventPayload"]["payload"]["form_update"][
            "slots"
        ][0]
        self.assertEqual(
            slot["value"], '<speaker audio="alice-sounds-game-ping-1.opus">'
        )
        state = self.hass.states.get(self.entity)
        self.assertEqual(state.state, "playing")
        self.assertEqual(state.attributes["media_content_id"], "original-track")
        self.assertEqual(state.attributes["volume_level"], 0.2)
        self.assertEqual(self.manager.public_status["rejection_sent"], 1)

    async def test_human_volume_change_during_cue_wins(self) -> None:
        self.fixture.manual_volume = 0.7
        await self.reject()
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.7
        )
        self.assertEqual(
            [name for name, _ in self.fixture.calls], ["volume_set", "send_command"]
        )

    async def test_human_lower_volume_before_dispatch_is_not_raised_or_restored(
        self,
    ) -> None:
        original = self.manager.call

        async def human_changes_before_call(service, entity, **data: Any) -> bool:
            state = self.hass.states.get(entity)
            self.hass.states.async_set(
                entity, state.state, {**state.attributes, "volume_level": 0.05}
            )
            return await original(service, entity, **data)

        with patch.object(self.manager, "call", human_changes_before_call):
            await self.reject()
        self.assertEqual(self.fixture.calls, [])
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.05
        )

    async def test_muted_or_zero_speaker_is_not_raised(self) -> None:
        before = self.hass.states.get(self.entity)
        for index, attrs in enumerate(
            (
                {"volume_level": 0.4, "is_volume_muted": True},
                {"volume_level": 0.0, "is_volume_muted": False},
            )
        ):
            self.hass.states.async_set(
                self.entity, before.state, {**before.attributes, **attrs}
            )
            await self.reject(f"muted:{index}")
        self.assertEqual(self.fixture.calls, [])
        self.assertEqual(self.manager.public_status["rejection_dropped"], 2)

    async def test_unavailable_or_restored_state_is_rejected_before_volume_io(
        self,
    ) -> None:
        before = self.hass.states.get(self.entity)
        for index, (state, attrs) in enumerate(
            (
                ("unknown", {}),
                ("unavailable", {}),
                ("playing", {"restored": True}),
            )
        ):
            self.hass.states.async_set(
                self.entity, state, {**before.attributes, **attrs}
            )
            await self.reject(f"unavailable:{index}")
        self.assertEqual(self.fixture.calls, [])

    async def test_missing_quiet_volume_readback_prevents_sound(self) -> None:
        async def ignore_volume(call) -> None:
            self.fixture.calls.append((call.service, dict(call.data)))

        self.hass.services.async_register("media_player", "volume_set", ignore_volume)
        await self.reject()
        # Without readback there is no sound, and the unseen lowering is undone.
        self.assertEqual(
            [(name, data["volume_level"]) for name, data in self.fixture.calls],
            [("volume_set", 0.1), ("volume_set", 0.2)],
        )
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.2
        )
        self.assertEqual(
            self.manager.public_status["rejection_drop_reason"],
            "quiet_volume_unconfirmed",
        )

    async def test_native_rejection_failure_restores_original_volume(self) -> None:
        async def reject_native(call) -> dict[str, str]:
            self.fixture.calls.append((call.service, dict(call.data)))
            return {"status": "ERROR"}

        self.hass.services.async_register(
            "yandex_station",
            "send_command",
            reject_native,
            supports_response=SupportsResponse.OPTIONAL,
        )
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.001):
            await self.reject()
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.2
        )
        self.assertEqual(self.manager.public_status["rejection_dropped"], 1)
        self.assertEqual(
            self.manager.public_status["rejection_drop_reason"],
            "yandex_native_response_rejected",
        )
        self.assertEqual(
            [name for name, _ in self.fixture.calls],
            ["volume_set", "send_command", "volume_set"],
        )

    async def test_late_native_ack_cannot_consume_reserved_quiet_interval(self) -> None:
        acknowledged = []
        restored = []
        original_media = self.fixture.media

        async def late_ack(_call) -> dict[str, str]:
            # Model a request already accepted by the speaker when its caller
            # tries to cancel the late acknowledgement.
            with suppress(asyncio.CancelledError):
                await asyncio.sleep(0.25)
            acknowledged.append(time.monotonic())
            return {"status": "SUCCESS"}

        async def observe_restore(call) -> None:
            if call.data["volume_level"] == 0.2:
                restored.append(time.monotonic())
            await original_media(call)

        self.hass.services.async_register(
            "yandex_station",
            "send_command",
            late_ack,
            supports_response=SupportsResponse.OPTIONAL,
        )
        self.hass.services.async_register("media_player", "volume_set", observe_restore)
        with (
            patch.object(rejection, "CUE_BUDGET", 1.0),
            patch.object(rejection, "CUE_SETTLE_SECONDS", 0.2),
        ):
            await self.reject()
        self.assertEqual(len(acknowledged), 1)
        self.assertEqual(len(restored), 1)
        self.assertGreaterEqual(restored[0] - acknowledged[0], 0.19)
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.2
        )

    async def test_cue_waits_for_spoken_label_and_its_restore(self) -> None:
        started = asyncio.Event()
        self.fixture.speech_gate = asyncio.Event()
        original_native = self.fixture.native

        async def observe_start(call) -> dict[str, str]:
            started.set()
            return await original_native(call)

        self.hass.services.async_register(
            "yandex_station",
            "send_command",
            observe_start,
            supports_response=SupportsResponse.OPTIONAL,
        )
        speech = asyncio.create_task(self.manager.announce("tv"))
        await asyncio.wait_for(started.wait(), 0.5)
        self.manager.rejections.submit("device_off", "waiting")
        await asyncio.sleep(0)
        self.assertEqual(
            [
                data["volume_level"]
                for name, data in self.fixture.calls
                if name == "volume_set"
            ],
            [0.4],
        )
        self.fixture.speech_gate.set()
        await speech
        await self.manager.rejections.drain()
        self.assertEqual(
            [
                data["volume_level"]
                for name, data in self.fixture.calls
                if name == "volume_set"
            ],
            [0.4, 0.2, 0.1, 0.2],
        )
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["media_content_id"],
            "original-track",
        )

    async def test_stop_reports_failed_recovery_without_changing_speech_status(
        self,
    ) -> None:
        await self.manager.announce("tv")
        before = self.spoken_status()
        started = asyncio.Event()
        original_media = self.fixture.media

        async def waiting_native(_call) -> dict[str, str]:
            started.set()
            await asyncio.Event().wait()
            return {"status": "SUCCESS"}

        async def fail_restore(call) -> None:
            if call.data["volume_level"] == 0.2:
                message = "restore failed during stop"
                raise RuntimeError(message)
            await original_media(call)

        self.hass.services.async_register(
            "yandex_station",
            "send_command",
            waiting_native,
            supports_response=SupportsResponse.OPTIONAL,
        )
        self.hass.services.async_register("media_player", "volume_set", fail_restore)
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.001):
            self.manager.rejections.submit("device_off", "stop-restore-failure")
            await asyncio.wait_for(started.wait(), 0.5)
            task = self.manager.rejections.task
            await self.manager.rejections.stop(0.01)
            with suppress(asyncio.CancelledError):
                await task
        self.assertTrue(task.cancelled())
        self.assertEqual(self.spoken_status(), before)
        self.assertEqual(
            self.manager.public_status["rejection_status"], "recovery_unconfirmed"
        )
        self.assertEqual(
            self.manager.public_status["rejection_recovery_reason"], "RuntimeError"
        )

    async def test_stop_retains_active_task_until_its_volume_recovery_finishes(
        self,
    ) -> None:
        started = asyncio.Event()

        async def waiting_native(_call) -> dict[str, str]:
            started.set()
            await asyncio.Event().wait()
            return {"status": "SUCCESS"}

        self.hass.services.async_register(
            "yandex_station",
            "send_command",
            waiting_native,
            supports_response=SupportsResponse.OPTIONAL,
        )
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.2):
            self.manager.rejections.submit("device_off", "shutdown")
            await asyncio.wait_for(started.wait(), 0.5)
            task = self.manager.rejections.task
            await self.manager.rejections.stop(0.01)
            self.assertIs(self.manager.rejections.task, task)
            self.assertFalse(task.done())
            with suppress(asyncio.CancelledError):
                await task
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.2
        )
        self.assertFalse(self.manager.services.pending)

    async def test_aisis_uses_existing_native_sound_and_confirms_restore(self) -> None:
        entity = self.config["aisis_entity"]
        self.hass.states.async_set(self.config["backend_entity"], "AISIS")
        self.hass.states.async_set(self.config["aisis_connected_entity"], "on")
        self.hass.states.async_set(
            entity, "playing", {"volume_level": 0.4, "media_content_id": "aisis-track"}
        )

        async def native_sound(call) -> None:
            self.fixture.calls.append((call.service, dict(call.data)))

        self.hass.services.async_register(
            "aisis_speaker", "send_directive", native_sound
        )
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.001):
            await self.reject()
        calls = self.fixture.calls
        self.assertEqual(
            [name for name, _ in calls], ["volume_set", "send_directive", "volume_set"]
        )
        self.assertEqual(
            calls[1][1],
            {
                "duid": "M00ZRW3008RAJG",
                "name": "smart_speaker_play_iot_sound",
                "arguments": {"isPowerOn": False},
            },
        )
        state = self.hass.states.get(entity)
        self.assertEqual(state.state, "playing")
        self.assertEqual(state.attributes["media_content_id"], "aisis-track")
        self.assertEqual(state.attributes["volume_level"], 0.4)
        self.assertFalse(self.manager.aisis_volume_recovery)

    async def test_quiet_readback_later_than_the_old_window_still_delivers_the_cue(
        self,
    ) -> None:
        # The speaker is quiet 0.6 s after the command; only its state push lags.
        self.lag_volume_feedback(0.6)
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.05):
            await self.reject()
        self.assertEqual(
            [name for name, _ in self.fixture.calls],
            ["volume_set", "send_command", "volume_set"],
        )
        self.assertEqual(self.native_device_volumes, [0.1])
        self.assertEqual(self.device_volume, 0.2)
        self.assertIsNone(self.manager.public_status["rejection_drop_reason"])
        self.assertEqual(self.manager.public_status["rejection_sent"], 1)

    async def test_lowering_that_never_reaches_state_drops_the_cue_and_is_undone(
        self,
    ) -> None:
        self.lag_volume_feedback(None)
        await self.reject()
        self.assertEqual(self.native_device_volumes, [])
        self.assertEqual(
            self.manager.public_status["rejection_drop_reason"],
            "quiet_volume_unconfirmed",
        )
        self.assertEqual(self.volume_commands(), [0.1, 0.2])
        self.assertEqual(self.device_volume, 0.2)

    async def test_state_push_after_the_cue_was_dropped_does_not_leave_speaker_quiet(
        self,
    ) -> None:
        # Later than any bounded confirmation window the controller may use.
        self.lag_volume_feedback(1.4)
        await self.reject()
        self.assertEqual(self.native_device_volumes, [])
        self.assertEqual(self.device_volume, 0.2)
        await asyncio.sleep(2.0)
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.2
        )

    async def test_human_volume_during_unconfirmed_lowering_is_not_overridden(
        self,
    ) -> None:
        self.lag_volume_feedback(None)
        asyncio.get_running_loop().call_later(0.1, self.publish_volume, 0.7)
        await self.reject()
        self.assertEqual(self.native_device_volumes, [])
        self.assertEqual(self.volume_commands(), [0.1])
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.7
        )

    async def test_lost_lowering_acknowledgement_is_undone_without_sound(self) -> None:
        self.lag_volume_feedback(None)

        async def lost_acknowledgement(call) -> None:
            self.fixture.calls.append((call.service, dict(call.data)))
            self.device_volume = call.data["volume_level"]
            if self.device_volume < 0.15:
                await asyncio.sleep(5)

        self.hass.services.async_register(
            "media_player", "volume_set", lost_acknowledgement
        )
        await self.reject()
        self.assertEqual(self.native_device_volumes, [])
        self.assertEqual(
            self.manager.public_status["rejection_drop_reason"], "ServiceTimeoutError"
        )
        self.assertEqual(self.volume_commands(), [0.1, 0.2])
        self.assertEqual(self.device_volume, 0.2)

    async def test_cancel_resistant_lowering_finishes_before_its_restore(self) -> None:
        self.lag_volume_feedback(None)
        release, started = self.hold_lowering()
        cue = asyncio.create_task(self.reject("press:1"))
        await started.wait()
        try:
            await asyncio.sleep(0.6)
            self.assertEqual(self.volume_commands(), [0.1])
            await self.reject("press:2")
            self.assertEqual(self.native_device_volumes, [])
            self.assertEqual(self.volume_commands(), [0.1])
            # Recovery must survive beyond the original controller deadline.
            await asyncio.sleep(3.1)
        finally:
            release.set()
            await cue
            await asyncio.sleep(0.1)
        self.assertEqual(self.volume_commands(), [0.1, 0.2])
        self.assertEqual(self.device_volume, 0.2)

    async def test_human_volume_after_late_lowering_is_not_overridden(self) -> None:
        self.lag_volume_feedback(None)
        release, started = self.hold_lowering(human_after_apply=0.7)
        cue = asyncio.create_task(self.reject())
        await started.wait()
        try:
            await asyncio.sleep(0.6)
            self.assertEqual(self.volume_commands(), [0.1])
        finally:
            release.set()
            await cue
            await asyncio.sleep(0.1)
        self.assertEqual(self.volume_commands(), [0.1])
        self.assertEqual(self.device_volume, 0.7)

    async def test_close_retains_ordered_recovery_of_cancel_resistant_lowering(
        self,
    ) -> None:
        self.lag_volume_feedback(None)
        release, started = self.hold_lowering()
        cue = asyncio.create_task(self.reject())
        await started.wait()
        try:
            await asyncio.sleep(0.6)
            began = time.monotonic()
            await self.manager.close()
            self.assertLess(time.monotonic() - began, 0.4)
            self.assertEqual(self.volume_commands(), [0.1])
        finally:
            release.set()
            await cue
            await asyncio.sleep(0.1)
        self.assertEqual(self.volume_commands(), [0.1, 0.2])
        self.assertEqual(self.device_volume, 0.2)
        self.assertFalse(self.manager.volume_recovery_tasks)
        self.assertFalse(self.manager.restore_echo)

    async def test_back_to_back_cues_are_never_sent_on_a_stale_quiet_state(
        self,
    ) -> None:
        # The first cue's restore is acknowledged before Home Assistant sees it,
        # so the second cue starts while the state still shows the quiet level.
        self.lag_volume_feedback(0.3)
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.05):
            self.manager.rejections.submit("device_off", "press:1")
            self.manager.rejections.submit("device_off", "press:2")
            await self.manager.rejections.drain()
        self.assertEqual(self.native_device_volumes, [0.1, 0.1])
        self.assertEqual(self.manager.public_status["rejection_sent"], 2)
        self.assertEqual(self.manager.public_status["rejection_dropped"], 0)
        self.assertEqual(self.device_volume, 0.2)
        await asyncio.sleep(0.8)
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.2
        )

    async def test_unconfirmed_restore_drops_the_next_cue_instead_of_guessing(
        self,
    ) -> None:
        # Home Assistant never shows the restored level, so the quiet-looking
        # state cannot be trusted as the next cue's baseline.
        self.lag_volume_feedback(lambda level: 0.05 if level < 0.15 else None)
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.05):
            self.manager.rejections.submit("device_off", "press:1")
            self.manager.rejections.submit("device_off", "press:2")
            await self.manager.rejections.drain()
        self.assertEqual(self.native_device_volumes, [0.1])
        self.assertEqual(self.manager.public_status["rejection_sent"], 1)
        self.assertEqual(self.manager.public_status["rejection_dropped"], 1)
        self.assertEqual(self.volume_commands(), [0.1, 0.2])
        self.assertEqual(self.device_volume, 0.2)

    async def test_human_volume_after_a_cue_ends_the_restore_wait(self) -> None:
        self.lag_volume_feedback(lambda level: 0.05 if level < 0.15 else None)
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.05):
            await self.reject("press:1")
            self.device_volume = 0.4
            self.publish_volume(0.4)
            started = time.monotonic()
            await self.reject("press:2")
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(self.native_device_volumes, [0.1, 0.1])
        self.assertEqual(self.volume_commands(), [0.1, 0.2, 0.1, 0.4])

    async def test_confirmed_restore_does_not_block_a_level_chosen_later(self) -> None:
        self.lag_volume_feedback(0.05)
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.05):
            await self.reject("press:1")
            await asyncio.sleep(0.2)
            # The restore is long visible; the human now picks the quiet level.
            self.device_volume = 0.1
            self.publish_volume(0.1)
            started = time.monotonic()
            await self.reject("press:2")
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(self.native_device_volumes, [0.1, 0.1])
        self.assertEqual(self.volume_commands(), [0.1, 0.2])

    async def test_unchanged_state_is_not_taken_for_a_seen_restore(self) -> None:
        # Every volume command shows up later than any readback window, so the
        # first cue's restore is sent while Home Assistant still shows the
        # original level. That level is a true baseline, never a reason to play
        # louder than the quiet level.
        self.lag_volume_feedback(1.4)
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.05):
            self.manager.rejections.submit("device_off", "press:1")
            self.manager.rejections.submit("device_off", "press:2")
            await self.manager.rejections.drain()
        self.assertTrue(all(level == 0.1 for level in self.native_device_volumes))
        self.assertEqual(self.manager.public_status["rejection_dropped"], 1)
        self.assertEqual(self.device_volume, 0.2)

    async def test_previous_restore_echo_does_not_skip_the_next_cue_recovery(
        self,
    ) -> None:
        # Acknowledgements and state pushes are separate; without speech events
        # the previous restore arrives during the next cue's real settle wait.
        self.lag_volume_feedback(1.4)
        self.fixture.missing_speech_events = True
        self.manager.rejections.submit("device_off", "press:1")
        self.manager.rejections.submit("device_off", "press:2")
        await self.manager.rejections.drain()
        self.assertEqual(self.native_device_volumes, [0.1])
        self.assertEqual(self.manager.public_status["rejection_dropped"], 1)
        self.assertEqual(self.volume_commands(), [0.1, 0.2, 0.1, 0.2])
        self.assertEqual(self.device_volume, 0.2)
        await asyncio.sleep(1.5)
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.2
        )

    def lag_scripted_feedback(self, arrivals) -> None:
        """State push n arrives arrivals[n] seconds after the start."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        commands = 0

        def delay(_level: float) -> float:
            nonlocal commands
            arrival = arrivals[commands]
            commands += 1
            return max(0.0, start + arrival - loop.time())

        self.lag_volume_feedback(delay)

    async def test_varying_feedback_delay_does_not_leave_the_speaker_quiet(
        self,
    ) -> None:
        # The first cue's lowering echo marks the second cue as overridden, its
        # restore echo is ours, and the second cue's own lowering echo lands after
        # its settle wait: the restore must still happen.
        self.lag_scripted_feedback([1.4, 2.4, 2.8, 4.0])
        self.fixture.missing_speech_events = True
        self.manager.rejections.submit("device_off", "press:1")
        self.manager.rejections.submit("device_off", "press:2")
        await self.manager.rejections.drain()
        self.assertEqual(self.volume_commands(), [0.1, 0.2, 0.1, 0.2])
        self.assertEqual(self.device_volume, 0.2)
        await asyncio.sleep(4.2)
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.2
        )

    async def test_human_volume_after_varying_delay_restore_echo_still_wins(
        self,
    ) -> None:
        self.lag_scripted_feedback([1.4, 2.4, 2.8, 4.0])
        self.fixture.missing_speech_events = True
        self.manager.rejections.submit("device_off", "press:1")
        self.manager.rejections.submit("device_off", "press:2")

        def human_volume() -> None:
            self.device_volume = 0.7
            self.publish_volume(0.7)

        self.echo_handles.append(
            asyncio.get_running_loop().call_later(2.5, human_volume)
        )
        await self.manager.rejections.drain()
        self.assertEqual(self.volume_commands(), [0.1, 0.2, 0.1])
        self.assertEqual(self.device_volume, 0.7)

    async def test_human_volume_during_overlapping_echoes_still_wins(self) -> None:
        self.lag_volume_feedback(1.4)
        self.fixture.missing_speech_events = True
        self.manager.rejections.submit("device_off", "press:1")
        self.manager.rejections.submit("device_off", "press:2")
        loop = asyncio.get_running_loop()

        def human_volume() -> None:
            self.device_volume = 0.7
            self.publish_volume(0.7)

        handle = loop.call_later(1.8, human_volume)
        self.echo_handles.append(handle)
        await self.manager.rejections.drain()
        self.assertEqual(self.native_device_volumes, [0.1])
        self.assertEqual(self.volume_commands(), [0.1, 0.2, 0.1])
        self.assertEqual(self.device_volume, 0.7)

    async def test_spoken_label_after_a_cue_does_not_adopt_the_lowered_level(
        self,
    ) -> None:
        # Only the cue's restore is slow to appear in Home Assistant.
        self.lag_volume_feedback(lambda level: 0.3 if level == 0.2 else 0)
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.05):
            await self.reject()
        await self.manager.announce("tv")
        self.assertEqual(self.volume_commands(), [0.1, 0.2, 0.4, 0.2])
        self.assertEqual(self.device_volume, 0.2)
        await asyncio.sleep(0.5)
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.2
        )

    async def test_metadata_update_does_not_confirm_a_restore_that_is_still_unseen(
        self,
    ) -> None:
        # The lowering is shown only after the quiet window; the restore never is.
        self.lag_volume_feedback(lambda level: 1.4 if level < 0.15 else None)
        await self.reject("press:1")
        await asyncio.sleep(0.1)
        state = self.hass.states.get(self.entity)
        self.hass.states.async_set(
            self.entity, state.state, {**state.attributes, "media_position": 7}
        )
        # The lowering's push has now landed, after that unrelated update.
        await asyncio.sleep(0.5)
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.1
        )
        await self.reject("press:2")
        self.assertEqual(self.native_device_volumes, [])
        self.assertEqual(self.manager.public_status["rejection_dropped"], 2)
        self.assertEqual(self.device_volume, 0.2)

    async def test_label_is_not_played_on_a_speaker_chosen_before_the_echo_wait(
        self,
    ) -> None:
        self.lag_volume_feedback(lambda level: 0.6 if level == 0.2 else 0)
        with patch.object(rejection, "CUE_SETTLE_SECONDS", 0.05):
            await self.reject()
        label = asyncio.create_task(self.manager.announce("tv"))
        await asyncio.sleep(0.1)
        self.hass.states.async_set(self.config["backend_entity"], "AISIS")
        self.hass.states.async_set(self.config["aisis_connected_entity"], "on")
        self.hass.states.async_set(
            self.config["aisis_entity"], "playing", {"volume_level": 0.4}
        )
        with self.assertRaises(ProviderNotReadyError):
            await label
        self.assertEqual(self.volume_commands(), [0.1, 0.2])

    async def test_lost_state_push_does_not_block_a_later_label_forever(self) -> None:
        # The speaker never pushes the lowered level, so Home Assistant keeps
        # showing the original one, which stays a true baseline.
        self.lag_volume_feedback(lambda level: None if level < 0.15 else 0)
        await self.reject()
        await self.manager.announce("tv")
        self.assertEqual(self.volume_commands(), [0.1, 0.2, 0.4, 0.2])
        self.assertEqual(self.device_volume, 0.2)

    async def test_unavailable_state_is_not_taken_for_the_lowered_level_being_shown(
        self,
    ) -> None:
        self.lag_volume_feedback(lambda level: 1.4 if level < 0.15 else None)
        await self.reject("press:1")
        await asyncio.sleep(0.1)
        state = self.hass.states.get(self.entity)
        self.hass.states.async_set(self.entity, "unavailable")
        self.hass.states.async_set(self.entity, state.state, dict(state.attributes))
        await asyncio.sleep(0.5)
        self.assertEqual(
            self.hass.states.get(self.entity).attributes["volume_level"], 0.1
        )
        await self.reject("press:2")
        self.assertEqual(self.native_device_volumes, [])
        self.assertEqual(self.manager.public_status["rejection_dropped"], 2)


if __name__ == "__main__":
    unittest.main()
