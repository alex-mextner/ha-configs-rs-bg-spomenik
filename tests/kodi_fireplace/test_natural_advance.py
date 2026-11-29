"""Only a correlated native EOF may advance an owned play-once recording."""

from __future__ import annotations

import threading
import time
from typing import Any
from uuid import uuid4

import test_rotation as fixtures


class NativeAdvanceTests(fixtures.FixtureBase):
    """Exercise EOF and manual intent through real controller transitions."""

    multi = fixtures.RotationCases.multi

    def event(self, controller, kind, identity=None) -> dict[str, Any]:
        identity = identity or controller._active
        return {
            "event": kind,
            "event_id": str(uuid4()),
            "attempt_id": identity["attempt_id"],
            "file_hash": identity["file_hash"],
            "occurred_at": time.time(),
            "duration_seconds": 3154,
        }

    def deliver(self, controller, event) -> None:
        self.assertTrue(
            callable(getattr(controller, "native_event", None)),
            "native event contract missing",
        )
        controller.native_event(event)
        controller._drain_events()

    def arm(self, controller) -> None:
        self.deliver(controller, self.event(controller, "started"))

    def test_natural_end_advances_once_without_repeating_the_recording(self) -> None:
        controller = self.multi()
        controller.start("explicit")
        self.arm(controller)
        event = self.event(controller, "ended")
        self.kodi.file, self.kodi.speed = None, 0
        self.deliver(controller, event)
        self.deliver(controller, event)
        self.assertEqual(controller.status()["source_id"], "local-1")
        self.assertEqual(self.kodi.repeat, "off")
        self.assertEqual(sum(call[0] == "Player.Open" for call in self.kodi.calls), 2)

    def assert_manual_revokes(self, kind) -> None:
        controller = self.multi()
        controller.start("explicit-" + kind)
        self.arm(controller)
        ended = self.event(controller, "ended")
        self.deliver(controller, self.event(controller, kind))
        self.kodi.file, self.kodi.speed = None, 0
        self.deliver(controller, ended)
        self.assertEqual(sum(call[0] == "Player.Open" for call in self.kodi.calls), 1)

    def test_manual_stop_revokes_automatic_end(self) -> None:
        self.assert_manual_revokes("stopped")

    def test_pause_waits_for_resume_and_rejects_an_older_end(self) -> None:
        controller = self.multi()
        controller.start("first")
        self.arm(controller)
        old_end = self.event(controller, "ended")
        own_file = self.kodi.file
        self.kodi.speed = 0
        self.deliver(controller, self.event(controller, "paused"))
        self.kodi.file = None
        self.deliver(controller, old_end)
        self.assertEqual(sum(call[0] == "Player.Open" for call in self.kodi.calls), 1)
        self.kodi.file, self.kodi.speed = own_file, 1
        self.deliver(controller, self.event(controller, "resumed"))
        fresh_end = self.event(controller, "ended")
        self.kodi.file = None
        self.deliver(controller, fresh_end)
        self.assertEqual(controller.status()["source_id"], "local-1")

    def test_seek_invalidates_pending_end_but_keeps_natural_continuation(self) -> None:
        controller = self.multi()
        controller.start("first")
        self.arm(controller)
        old_end = self.event(controller, "ended")
        own_file = self.kodi.file
        self.deliver(controller, self.event(controller, "seek"))
        self.kodi.file = None
        self.deliver(controller, old_end)
        self.assertEqual(sum(call[0] == "Player.Open" for call in self.kodi.calls), 1)
        self.kodi.file = own_file
        fresh_end = self.event(controller, "ended")
        self.kodi.file = None
        self.deliver(controller, fresh_end)
        self.assertEqual(controller.status()["source_id"], "local-1")

    def test_manual_replacement_revokes_automatic_end(self) -> None:
        self.assert_manual_revokes("replaced")

    def test_manual_speed_revokes_automatic_end(self) -> None:
        self.assert_manual_revokes("speed")

    def test_delayed_eof_from_previous_attempt_does_not_replace_new_playback(
        self,
    ) -> None:
        controller = self.multi()
        controller.start("first")
        self.arm(controller)
        event = self.event(controller, "ended")
        controller.start("newer")
        newer_file = self.kodi.file
        self.deliver(controller, event)
        self.assertEqual(self.kodi.file, newer_file)
        self.assertEqual(controller.status()["request_id"], "newer")

    def test_absence_without_native_eof_never_opens_another_source(self) -> None:
        controller = self.multi()
        controller.start("first")
        self.arm(controller)
        self.kodi.file, self.kodi.speed = None, 0
        controller.observe()
        self.assertEqual(sum(call[0] == "Player.Open" for call in self.kodi.calls), 1)

    def test_eof_does_not_replace_unrelated_audio_or_video(self) -> None:
        controller = self.multi()
        controller.start("first")
        self.arm(controller)
        ended = self.event(controller, "ended")
        self.kodi.file = "/private/user-movie.mkv"
        self.deliver(controller, ended)
        self.assertEqual(self.kodi.file, "/private/user-movie.mkv")
        self.assertEqual(sum(call[0] == "Player.Open" for call in self.kodi.calls), 1)

    def test_explicit_next_is_available_and_respects_current_ownership(self) -> None:
        controller = self.multi()
        self.assertTrue(
            callable(getattr(controller, "next", None)), "next action missing"
        )
        with self.assertRaisesRegex(fixtures.fireplace.FireplaceError, "not_playing"):
            controller.next("not-started")
        controller.start("first")
        self.assertEqual(controller.next("next")["source_id"], "local-1")
        self.kodi.file = "/private/newer-video.mkv"
        with self.assertRaisesRegex(fixtures.fireplace.FireplaceError, "not_playing"):
            controller.next("manual-wins")
        self.assertEqual(self.kodi.file, "/private/newer-video.mkv")

    def test_manual_stop_during_automatic_preparation_prevents_late_open(self) -> None:
        controller = self.multi()
        controller.start("first")
        self.arm(controller)
        ended = self.event(controller, "ended")
        stopped = self.event(controller, "stopped")
        entered, release = threading.Event(), threading.Event()
        failures = []

        def resolve(source, _deadline) -> dict[str, Any]:
            entered.set()
            release.wait(1)
            return {"file": source["path"]}

        controller._resolver = resolve
        self.kodi.file = None
        controller.native_event(ended)

        def drain() -> None:
            try:
                controller._drain_events()
            except fixtures.fireplace.FireplaceError as error:
                failures.append(str(error))

        worker = threading.Thread(target=drain)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertTrue(controller.native_event(stopped)["accepted"])
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(sum(call[0] == "Player.Open" for call in self.kodi.calls), 1)
        self.assertEqual(failures, [], "The event worker contains callback failures")
        self.assertEqual(controller.status()["error"], "cancelled")
        self.assertTrue(controller._events.empty())

    def test_failed_owned_source_recovers_without_confusing_its_own_replacement_stop(
        self,
    ) -> None:
        controller = self.multi()
        controller.start("first")
        self.arm(controller)
        old_stop = self.event(controller, "stopped")
        original = controller._rpc

        def replacing(method, params, deadline) -> Any:
            if method in {"Player.Open", "Player.Stop"}:
                controller.native_event(old_stop)
            return original(method, params, deadline)

        controller._rpc = replacing
        self.deliver(controller, self.event(controller, "failed"))
        self.assertEqual(controller.status()["source_id"], "local-1")
        self.assertTrue(controller.status()["progressing"])
