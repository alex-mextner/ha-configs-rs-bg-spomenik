# Copyright (C) 2026 alex-mextner
"""Exercise public preparation cancellation on the real fireplace controller."""

from __future__ import annotations

import json
import threading
import time
from typing import Any
from uuid import uuid4

import test_rotation as rotation_fixture


class PublicPreparationCancellationTests(rotation_fixture.FixtureBase):
    """Cancel old preparation without native cleanup or lost active delivery."""

    def multi(self, **options: Any) -> Any:
        return rotation_fixture.RotationCases.multi(self, **options)

    def start_background(self, controller, request_id) -> tuple[threading.Thread, list]:
        results = []

        def run() -> None:
            try:
                results.append(controller.start(request_id))
            except rotation_fixture.fireplace.FireplaceError as error:
                results.append(error)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        return thread, results

    def blocked_resolver(
        self, blocked_source: str
    ) -> tuple[Any, threading.Event, threading.Event]:
        entered, release = threading.Event(), threading.Event()
        generation = self.root / "youtube/current-request.json"

        def resolve(source, deadline) -> dict[str, str]:
            if source["id"] == blocked_source:
                attempt = json.loads(generation.read_text())["request_id"]
                entered.set()
                while not release.wait(0.01):
                    if json.loads(generation.read_text())["request_id"] != attempt:
                        break
                    if time.monotonic() >= deadline:
                        message = "fixture preparation deadline"
                        raise TimeoutError(message)
            return {"file": source["path"], "title": source["title"]}

        return resolve, entered, release

    def test_idle_identity_and_cancellation_do_not_touch_native_media(self) -> None:
        controller = self.multi()
        self.assertIsNone(controller.preparation_identity())
        self.assertFalse(controller.cancel_preparation(None))
        self.assertEqual(self.kodi.calls, [])

    def test_pending_cancellation_is_durable_and_dispatches_no_actor(self) -> None:
        resolver, entered, release = self.blocked_resolver("local-0")
        self.addCleanup(release.set)
        controller = self.multi(resolver=resolver)
        thread, results = self.start_background(controller, "pending-old")
        self.assertTrue(entered.wait(1))
        identity = controller.preparation_identity()
        self.assertIsInstance(identity, str)
        self.assertTrue(controller.cancel_preparation(identity))
        generation_path = self.root / "youtube/current-request.json"
        self.assertTrue(
            json.loads(generation_path.read_text())["preparation_cancelled"]
        )
        release.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertTrue(any(isinstance(result, Exception) for result in results))
        controller.observe()
        generation = json.loads(
            (self.root / "youtube/current-request.json").read_text()
        )
        self.assertTrue(generation["preparation_cancelled"])
        self.assertFalse(generation["cancelled"])
        self.assertIsNone(
            json.loads((self.root / "fireplace-selection.json").read_text())["pending"]
        )
        self.assertFalse(
            any(name in {"Player.Open", "Player.Stop"} for name, _ in self.kodi.calls)
        )

    def test_cancelled_replacement_preserves_active_generation_and_playback(
        self,
    ) -> None:
        resolver, entered, release = self.blocked_resolver("local-1")
        self.addCleanup(release.set)
        controller = self.multi(resolver=resolver)
        controller.start("active-old")
        before = json.loads((self.root / "fireplace-selection.json").read_text())[
            "active"
        ]
        native = self.kodi.file
        thread, _ = self.start_background(controller, "cancelled-replacement")
        self.assertTrue(entered.wait(1))
        self.kodi.calls.clear()
        self.assertTrue(
            controller.cancel_preparation(controller.preparation_identity())
        )
        generation_path = self.root / "youtube/current-request.json"
        self.assertTrue(
            json.loads(generation_path.read_text())["preparation_cancelled"]
        )
        release.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        controller.observe()
        selection = json.loads((self.root / "fireplace-selection.json").read_text())
        generation = json.loads(
            (self.root / "youtube/current-request.json").read_text()
        )
        self.assertEqual(selection["active"], before)
        self.assertIsNone(selection["pending"])
        self.assertEqual(generation["request_id"], before["attempt_id"])
        self.assertFalse(generation["cancelled"])
        self.assertEqual(self.kodi.file, native)
        self.assertFalse(
            any(
                name in {"Player.Open", "Player.Stop", "Player.SetRepeat"}
                for name, _ in self.kodi.calls
            )
        )

    def test_stale_cancellation_identity_cannot_cancel_a_newer_launch(self) -> None:
        resolver, entered, release = self.blocked_resolver("local-0")
        self.addCleanup(release.set)
        controller = self.multi(resolver=resolver)
        thread, _ = self.start_background(controller, "first")
        self.assertTrue(entered.wait(1))
        old = controller.preparation_identity()
        release.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        resolver, entered, release = self.blocked_resolver("local-1")
        self.addCleanup(release.set)
        # Replace only the injected provider fixture between completed requests.
        controller._resolver = resolver
        thread, _ = self.start_background(controller, "newer")
        self.assertTrue(entered.wait(1))
        current = controller.preparation_identity()
        self.assertNotEqual(current, old)
        generation = (self.root / "youtube/current-request.json").read_bytes()
        self.assertFalse(controller.cancel_preparation(old))
        self.assertEqual(
            (self.root / "youtube/current-request.json").read_bytes(), generation
        )
        release.set()
        thread.join(timeout=2)
        self.assertEqual(controller.status()["request_id"], "newer")

    def test_crash_after_fence_retires_pending_without_stopping_active(self) -> None:
        controller = self.multi()
        controller.start("preserved-active")
        state = self.root / "fireplace-selection.json"
        selection = json.loads(state.read_text())
        active = selection["active"]
        abandoned = str(uuid4())
        selection["pending"] = {
            **active,
            "source_id": "local-1",
            "request_id": "abandoned",
            "attempt_id": abandoned,
            "phase": "prepared",
        }
        state.write_text(json.dumps(selection))
        generation = self.root / "youtube/current-request.json"
        generation.write_text(
            json.dumps(
                {
                    "request_id": abandoned,
                    "cancelled": False,
                    "intent_seq": 10,
                    "preparation_cancelled": True,
                }
            )
        )
        self.kodi.calls.clear()
        recovered = self.multi()
        recovered.observe()
        self.assertIsNone(json.loads(state.read_text())["pending"])
        self.assertEqual(
            json.loads(generation.read_text())["request_id"], active["attempt_id"]
        )
        # Restart cannot reconstruct unseen manual controls or arm an old start event.
        self.assertEqual(
            json.loads(state.read_text())["active"],
            {**active, "native_start_pending": False, "autoplay_armed": False},
        )
        self.assertFalse(
            any(name in {"Player.Stop", "Player.Open"} for name, _ in self.kodi.calls)
        )

    def test_new_explicit_start_clears_preparation_cancellation(self) -> None:
        resolver, entered, release = self.blocked_resolver("local-0")
        self.addCleanup(release.set)
        controller = self.multi(resolver=resolver)
        thread, _ = self.start_background(controller, "cancelled")
        self.assertTrue(entered.wait(1))
        self.assertTrue(
            controller.cancel_preparation(controller.preparation_identity())
        )
        generation_path = self.root / "youtube/current-request.json"
        self.assertTrue(
            json.loads(generation_path.read_text())["preparation_cancelled"]
        )
        release.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        proof = controller.start("fresh-explicit")
        self.assertEqual(proof["state"], "playing")
        generation = json.loads(
            (self.root / "youtube/current-request.json").read_text()
        )
        self.assertFalse(generation.get("preparation_cancelled", False))
