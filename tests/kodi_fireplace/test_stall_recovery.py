"""A silent mid-recording freeze must not wait for the advertised end."""

from __future__ import annotations

import hashlib
import time
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import test_rotation as fixtures


class Timer:
    """Retain cancelled callbacks so tests can deliver a real cancellation race."""

    def __init__(self, clock, delay, callback) -> None:
        self.clock, self.delay, self.callback = clock, delay, callback
        self.due = None
        self.cancelled = False
        self.daemon = False

    def start(self) -> None:
        self.due = self.clock.now + self.delay

    def cancel(self) -> None:
        self.cancelled = True


class Timers:
    """Advance only scheduled watchdog work without sleeping through a recording."""

    def __init__(self) -> None:
        self.now = 0.0
        self.created = []

    def timer(self, delay, callback) -> Timer:
        timer = Timer(self, delay, callback)
        self.created.append(timer)
        return timer

    def advance(self, seconds) -> None:
        self.now += seconds
        ready = [
            timer
            for timer in self.created
            if not timer.cancelled and timer.due is not None and timer.due <= self.now
        ]
        for timer in ready:
            timer.cancelled = True
            timer.callback()


class ClockKodi(fixtures.Kodi):
    """Freeze the real native playback clock while keeping a responsive RPC."""

    def __init__(self) -> None:
        super().__init__()
        self.frozen_file = None
        self.position = 900.0

    def freeze(self) -> None:
        self.frozen_file = self.file

    def rpc(self, method, params, deadline) -> Any:
        result = super().rpc(method, params, deadline)
        if method == "Player.GetProperties" and self.file == self.frozen_file:
            result["time"] = {"seconds": self.position}
        return result


class SilentStallTests(fixtures.FixtureBase):
    """Exercise actual source ownership and guarded replacement with virtual timers."""

    multi = fixtures.RotationCases.multi

    def setUp(self) -> None:
        super().setUp()
        self.kodi = ClockKodi()
        self.timers = Timers()
        timer_patch = patch.object(
            fixtures.fireplace._rotation.threading, "Timer", self.timers.timer
        )
        timer_patch.start()
        self.addCleanup(timer_patch.stop)

    def event(self, controller, kind) -> dict[str, Any]:
        identity = controller._active
        return {
            "event": kind,
            "event_id": uuid4().hex,
            "attempt_id": identity["attempt_id"],
            "file_hash": identity["file_hash"],
            "occurred_at": time.time(),
            "duration_seconds": 3154,
        }

    def deliver(self, controller, kind) -> None:
        controller.native_event(self.event(controller, kind))
        controller._drain_events()

    def begin(self, **options: Any) -> Any:
        controller = self.multi(**options)
        controller.start("explicit")
        monitor_patch = patch.object(controller, "start_monitor")
        monitor_patch.start()
        self.addCleanup(monitor_patch.stop)
        controller._auto_monitor = True
        controller._watchdog_clock = lambda: self.timers.now
        self.deliver(controller, "started")
        return controller

    def advance(self, controller, seconds=30) -> None:
        self.timers.advance(seconds)
        controller._drain_events()

    def opens(self) -> int:
        return sum(method == "Player.Open" for method, _params in self.kodi.calls)

    def test_mid_recording_stall_recovers_after_two_separated_observations(
        self,
    ) -> None:
        controller = self.begin()
        self.kodi.freeze()
        before = len(self.kodi.calls)
        self.advance(controller, 29)
        self.assertEqual(len(self.kodi.calls), before)
        self.advance(controller, 1)
        self.assertGreater(len(self.kodi.calls), before)
        self.assertEqual(self.opens(), 1, "One observation cannot prove a stall")
        self.advance(controller)
        self.assertEqual(self.opens(), 2, "A 15-minute freeze cannot wait for EOF")
        self.assertEqual(controller.status()["source_id"], "local-1")
        self.assertEqual(controller.delivery_identities()[0]["intent_id"], "explicit")
        self.assertEqual(self.kodi.repeat, "off")

    def test_healthy_progress_and_a_short_buffering_pause_do_not_replace(self) -> None:
        controller = self.begin()
        self.kodi.freeze()
        self.advance(controller)
        for position in (930, 960, 990):
            self.kodi.position = position
            self.advance(controller)
        self.assertEqual(self.opens(), 1)
        self.assertTrue(any(not timer.cancelled for timer in self.timers.created))

    def test_pause_cancels_even_queued_timer_and_resume_starts_a_fresh_window(
        self,
    ) -> None:
        controller = self.begin()
        self.kodi.freeze()
        old = self.timers.created[-1]
        self.kodi.speed = 0
        self.deliver(controller, "paused")
        before = len(self.kodi.calls)
        old.callback()
        self.advance(controller, 300)
        self.assertEqual(len(self.kodi.calls), before, "Paused playback must not poll")
        self.kodi.speed = 1
        self.deliver(controller, "resumed")
        self.advance(controller)
        self.assertEqual(self.opens(), 1)
        self.advance(controller)
        self.assertEqual(self.opens(), 2)

    def test_seek_discards_old_stall_evidence_without_disabling_later_recovery(
        self,
    ) -> None:
        controller = self.begin()
        self.kodi.freeze()
        self.advance(controller)
        old = self.timers.created[-1]
        self.kodi.position = 100
        self.deliver(controller, "seek")
        before = len(self.kodi.calls)
        old.callback()
        controller._drain_events()
        self.assertEqual(len(self.kodi.calls), before)
        self.advance(controller)
        self.assertEqual(self.opens(), 1)
        self.advance(controller)
        self.assertEqual(self.opens(), 2)

    def assert_nonplaying_stops_checks(self, change) -> None:
        controller = self.begin()
        self.kodi.freeze()
        self.advance(controller)
        change()
        self.advance(controller)
        before = len(self.kodi.calls)
        self.advance(controller, 300)
        self.assertEqual(len(self.kodi.calls), before)
        self.assertEqual(self.opens(), 1)
        self.assertFalse(any(not timer.cancelled for timer in self.timers.created))

    def test_unrelated_video_stops_progress_checks_without_mutation(self) -> None:
        self.assert_nonplaying_stops_checks(
            lambda: setattr(self.kodi, "file", "/private/user-movie.mkv")
        )
        self.assertEqual(self.kodi.file, "/private/user-movie.mkv")
        self.assertFalse(any(method == "Player.Stop" for method, _ in self.kodi.calls))

    def test_silent_native_pause_stops_checks_until_a_resume_callback(self) -> None:
        self.assert_nonplaying_stops_checks(lambda: setattr(self.kodi, "speed", 0))

    def test_absent_player_without_eof_never_advances(self) -> None:
        self.assert_nonplaying_stops_checks(lambda: setattr(self.kodi, "file", None))

    def test_repeat_change_revokes_progress_recovery(self) -> None:
        self.assert_nonplaying_stops_checks(lambda: setattr(self.kodi, "repeat", "all"))
        self.assertEqual(self.kodi.repeat, "all")

    def test_manual_pause_racing_the_confirmation_read_fences_replacement(self) -> None:
        controller = self.begin()
        self.kodi.freeze()
        self.advance(controller)
        original = controller._rpc
        sent = False

        def racing(method, params, deadline) -> Any:
            nonlocal sent
            result = original(method, params, deadline)
            if method == "Player.GetProperties" and not sent:
                sent = True
                self.kodi.speed = 0
                controller.native_event(self.event(controller, "paused"))
            return result

        controller._rpc = racing
        self.advance(controller)
        self.assertTrue(sent)
        self.assertEqual(self.opens(), 1)
        self.assertFalse(any(not timer.cancelled for timer in self.timers.created))

    def assert_pause_during_recovery(self, *, callback: bool) -> None:
        controller = self.begin()
        self.kodi.freeze()
        old_file = self.kodi.file
        self.advance(controller)

        def resolve(source, _deadline) -> dict[str, Any]:
            self.kodi.speed = 0
            if callback:
                controller.native_event(self.event(controller, "paused"))
            return {"file": source["path"]}

        controller._resolver = resolve
        # Cancellation is contained per event; native ownership and subsequent
        # resume are the observable contract, not a private drain exception.
        self.advance(controller)
        controller._drain_events()
        self.assertEqual(self.kodi.file, old_file)
        self.assertEqual(self.kodi.speed, 0)
        self.assertIsNone(controller.preparation_identity())
        self.assertEqual(controller.delivery_identities()[0]["intent_id"], "explicit")
        self.assertEqual(self.opens(), 1)
        self.assertFalse(any(not timer.cancelled for timer in self.timers.created))
        controller._resolver = None
        self.kodi.speed = 1
        self.deliver(controller, "resumed")
        self.advance(controller)
        self.assertEqual(self.opens(), 1)
        self.advance(controller)
        self.assertEqual(self.opens(), 2, "Resume must preserve the same owned queue")

    def test_native_pause_during_recovery_preparation_suspends_until_resume(
        self,
    ) -> None:
        self.assert_pause_during_recovery(callback=True)

    def test_final_native_pause_wins_even_when_its_callback_is_delayed(self) -> None:
        self.assert_pause_during_recovery(callback=False)

    def test_new_explicit_next_rejects_a_queued_watchdog_from_the_old_attempt(
        self,
    ) -> None:
        controller = self.begin()
        self.kodi.freeze()
        self.advance(controller)
        old = self.timers.created[-1]
        controller.next("newer-human-intent")
        self.deliver(controller, "started")
        before = len(self.kodi.calls)
        old.callback()
        controller._drain_events()
        self.assertEqual(len(self.kodi.calls), before)
        self.assertEqual(self.opens(), 2)
        self.assertEqual(controller.status()["request_id"], "newer-human-intent")

    def test_closed_controller_ignores_a_timer_already_queued_for_delivery(
        self,
    ) -> None:
        controller = self.begin()
        old = self.timers.created[-1]
        controller.close()
        before = len(self.kodi.calls)
        old.callback()
        self.advance(controller, 300)
        self.assertEqual(len(self.kodi.calls), before)

    def test_silent_stall_recovery_is_bounded_even_with_an_unused_fourth_source(
        self,
    ) -> None:
        sources = []
        for index in range(4):
            path = self.root / f"long-{index}.webm"
            path.write_bytes(f"reviewed fixture {index}".encode())
            sources.append(
                {
                    "id": f"long-{index}",
                    "kind": "local",
                    "path": str(path),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }
            )
        controller = self.begin(sources=sources)
        for attempt in range(3):
            self.kodi.freeze()
            self.advance(controller)
            self.advance(controller)
            if attempt < 2:
                self.deliver(controller, "started")
        self.assertEqual(self.opens(), 3)
        self.assertEqual(controller.status()["error"], "recovery_exhausted")
        self.assertFalse(any(not timer.cancelled for timer in self.timers.created))
