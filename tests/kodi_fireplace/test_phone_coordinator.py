# Copyright (C) 2026 alex-mextner
"""Exercise the real shared coordinator with fake appliance transports only."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_host_media_intent as intent  # noqa: E402 - standalone discovery
import ha_youtube_cast as cast  # noqa: E402 - standalone discovery
import ha_youtube_cast_backend as backend  # noqa: E402 - standalone discovery
from ha_youtube_cast_power import PowerSnapshot  # noqa: E402 - standalone discovery


class Power:
    """An independently mutable HA authority, without real power operations."""

    def __init__(self) -> None:
        self.value = PowerSnapshot(
            "before",
            display_on=False,
            kodi_on=False,
            last_on=False,
            target=None,
            error=None,
        )
        self.calls = []
        self.before_dispatch = None
        self.missing_revision = False

    def ready(self) -> bool:
        return True

    def snapshot(self, deadline) -> PowerSnapshot:
        self.calls.append("read")
        if self.missing_revision:
            cast.reject("power_revision_invalid")
        return self.value

    def refresh(self, deadline) -> PowerSnapshot:
        self.calls.append("refresh")
        self.missing_revision = False
        return self.value

    def wake_if_current(self, before, deadline, *, may_dispatch) -> PowerSnapshot:
        if self.before_dispatch:
            self.before_dispatch()
        if not may_dispatch():
            cast.reject("intent_changed")
        self.calls.append("wake")
        if self.value.revision != before:
            cast.reject("power_intent_changed")
        self.value = PowerSnapshot(
            "accepted",
            display_on=True,
            kodi_on=True,
            last_on=True,
            target=None,
            error=None,
        )
        return self.value


class Native:
    """Retain actual Kodi RPC schemas and change identity at chosen boundaries."""

    def __init__(self) -> None:
        self.file = None
        self.calls = []
        self.on_read = None

    def rpc(self, method, params, deadline) -> Any:
        self.calls.append((method, params))
        if method == "Player.GetActivePlayers":
            return (
                []
                if self.file is None
                else [{"type": "video", "playerid": 1, "playertype": "internal"}]
            )
        if method == "Player.GetItem":
            result = {"item": {"file": self.file}}
            if self.on_read:
                self.on_read()
            return result
        if method == "Player.Open":
            self.file = params["item"]["file"]
        return "OK"

    def actors(self) -> list:
        return [row for row in self.calls if not row[0].startswith("Player.Get")]


class SharedMediaIntentTests(unittest.TestCase):
    """Fresh phone intent and fireplace intent share one durable admission boundary."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="phone-intent-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "media-intent.json"
        self.power, self.native = Power(), Native()
        self.cancelled = []
        self.preparation_id = "initial-preparation"
        self.coordinator = self.make()
        self.request = cast.CastRequest(
            str(uuid4()), str(uuid4()), "c" * 64, "L_LUpnjgPso", 0.0
        )
        self.deadline = time.monotonic() + 20

    def make(self) -> intent.MediaIntentCoordinator:
        return intent.MediaIntentCoordinator(
            self.path,
            self.power,
            self.native.rpc,
            fireplace_identity=lambda: self.preparation_id,
            cancel_fireplace=self.cancel_preparation,
        )

    def cancel_preparation(self, expected) -> None:
        if expected == self.preparation_id:
            self.cancelled.append("preparation-only")

    def claim(self) -> str:
        return self.coordinator.claim(self.request, self.deadline)

    def opening(self) -> str:
        lease = self.claim()
        self.coordinator.wake(self.request, lease, self.deadline)
        self.coordinator.mutate(
            self.request,
            lease,
            None,
            "Player.Open",
            {
                "item": {"file": backend.adapter_url(self.request.request_id)},
                "options": {"resume": backend.kodi_time(0)},
            },
            deadline=self.deadline,
        )
        return lease

    def test_construction_and_capabilities_do_not_poll_or_wake(self) -> None:
        self.assertTrue(self.coordinator.ready())
        self.assertEqual([], self.power.calls)
        self.assertEqual([], self.native.calls)
        self.assertEqual([], self.cancelled)

    def test_claim_fences_preparation_but_never_stops_active_fireplace(self) -> None:
        self.power.value = PowerSnapshot(
            "on", display_on=True, kodi_on=True, last_on=True, target=None, error=None
        )
        self.native.file = "existing-fireplace.mpd"
        lease = self.claim()
        self.assertTrue(self.coordinator.current(self.request, lease, self.deadline))
        self.assertEqual(["preparation-only"], self.cancelled)
        self.assertEqual([], self.native.actors())
        self.assertEqual("existing-fireplace.mpd", self.native.file)

    def test_fresh_explicit_play_uses_guarded_power_then_exact_adapter(self) -> None:
        self.opening()
        self.assertEqual(1, self.power.calls.count("wake"))
        self.assertEqual(
            ["Player.Open"], [method for method, _ in self.native.actors()]
        )
        self.assertEqual(backend.adapter_url(self.request.request_id), self.native.file)

    def test_same_ready_power_needs_no_duplicate_wake(self) -> None:
        self.power.value = PowerSnapshot(
            "on", display_on=True, kodi_on=True, last_on=True, target=None, error=None
        )
        self.opening()
        self.assertNotIn("wake", self.power.calls)

    def test_new_power_intent_prevents_wake_and_open(self) -> None:
        lease = self.claim()
        self.power.value = replace(self.power.value, revision="newer-off")
        with self.assertRaises(cast.CastRejected):
            self.coordinator.wake(self.request, lease, self.deadline)
        self.assertNotIn("wake", self.power.calls)
        self.assertEqual([], self.native.actors())

    def test_phone_cancellation_during_authentication_cannot_dispatch_wake(
        self,
    ) -> None:
        lease = self.claim()
        self.power.before_dispatch = lambda: self.coordinator.cancel(
            self.request, lease
        )
        with self.assertRaises(cast.CastRejected):
            self.coordinator.wake(self.request, lease, self.deadline)
        self.assertNotIn("wake", self.power.calls)
        self.assertEqual([], self.native.actors())

    def test_changed_native_item_during_preparation_is_preserved(self) -> None:
        self.power.value = PowerSnapshot(
            "on", display_on=True, kodi_on=True, last_on=True, target=None, error=None
        )
        self.native.file = "first-human.mkv"
        lease = self.claim()
        self.native.file = "newer-human.mkv"
        with self.assertRaises(cast.CastRejected):
            self.coordinator.wake(self.request, lease, self.deadline)
        self.assertEqual([], self.native.actors())
        self.assertEqual("newer-human.mkv", self.native.file)

    def test_reloaded_cancelled_intent_never_becomes_current(self) -> None:
        lease = self.claim()
        self.coordinator.cancel(self.request, lease)
        reloaded = self.make()
        self.assertFalse(reloaded.current(self.request, lease, self.deadline))
        self.assertEqual([], self.native.actors())

    def test_new_phone_request_cancels_only_the_older_lease(self) -> None:
        older = self.claim()
        new_request = replace(
            self.request, request_id=str(uuid4()), command_id="d" * 64
        )
        newer = self.coordinator.claim(new_request, self.deadline)
        self.coordinator.cancel(self.request, older)
        self.assertTrue(self.coordinator.current(new_request, newer, self.deadline))
        self.assertEqual([], self.native.actors())

    def test_new_fireplace_admission_revokes_phone_controls_and_preparation(
        self,
    ) -> None:
        lease = self.opening()
        self.coordinator.admit_fireplace("voice-new", self.deadline)
        self.assertFalse(self.coordinator.current(self.request, lease, self.deadline))
        count = len(self.native.actors())
        with self.assertRaises(cast.CastRejected):
            self.coordinator.mutate(
                self.request,
                lease,
                backend.digest(self.native.file),
                "Player.Stop",
                {"playerid": 1},
                deadline=self.deadline,
            )
        self.assertEqual(count, len(self.native.actors()))

    def test_cast_admission_blocks_old_fireplace_actor_rpc(self) -> None:
        self.power.value = PowerSnapshot(
            "on", display_on=True, kodi_on=True, last_on=True, target=None, error=None
        )
        self.coordinator.admit_fireplace("voice-old", self.deadline)
        self.claim()
        with self.assertRaises(cast.CastRejected):
            self.coordinator.fireplace_rpc(
                "Player.SetRepeat", {"playerid": 1, "repeat": "one"}, self.deadline
            )
        self.assertEqual([], self.native.actors())
        self.assertEqual(
            [],
            self.coordinator.fireplace_rpc(
                "Player.GetActivePlayers", {}, self.deadline
            ),
        )

    def test_foreign_item_cannot_receive_global_sound_control(self) -> None:
        lease = self.opening()
        expected = backend.digest(self.native.file)
        self.native.file = "newer-human.mkv"
        with self.assertRaises(cast.CastRejected):
            self.coordinator.mutate(
                self.request,
                lease,
                expected,
                "Application.SetMute",
                {"mute": False},
                deadline=self.deadline,
            )
        self.assertEqual(
            ["Player.Open"], [method for method, _ in self.native.actors()]
        )

    def test_native_end_requires_current_request_and_matching_file(self) -> None:
        self.opening()
        expected = backend.digest(self.native.file)
        self.assertFalse(self.coordinator.ended(self.request, expected))
        event = {
            "event": "ended",
            "request_id": self.request.request_id,
            "session_id": self.request.session_id,
            "file_sha256": expected,
        }
        with self.assertRaises(cast.CastRejected):
            self.coordinator.native_event(event, self.deadline)
        self.assertFalse(self.coordinator.ended(self.request, expected))
        self.native.file = None
        for wrong in ({"session_id": str(uuid4())}, {"file_sha256": "0" * 64}):
            with self.subTest(wrong=wrong), self.assertRaises(cast.CastRejected):
                self.coordinator.native_event(event | wrong, self.deadline)
            self.assertFalse(self.coordinator.ended(self.request, expected))
        self.coordinator.native_event(event, self.deadline)
        self.assertTrue(self.coordinator.ended(self.request, expected))
        self.assertFalse(
            self.coordinator.ended(
                replace(self.request, request_id=str(uuid4())), expected
            )
        )

    def test_corrupt_or_linked_durable_intent_disables_binding(self) -> None:
        self.claim()
        self.path.write_text("{broken")
        self.assertFalse(self.make().ready())
        self.path.unlink()
        target = self.path.with_name("unrelated.json")
        target.write_text(json.dumps({}))
        self.path.symlink_to(target)
        self.assertFalse(self.make().ready())
        self.assertEqual([], self.native.actors())

    def test_only_fresh_claim_publishes_missing_startup_revision(self) -> None:
        self.power.missing_revision = True
        self.assertTrue(self.coordinator.ready())
        self.assertEqual([], self.power.calls)
        lease = self.claim()
        self.assertTrue(self.coordinator.current(self.request, lease, self.deadline))
        self.assertEqual(1, self.power.calls.count("refresh"))
        self.assertNotIn("wake", self.power.calls)

    def test_preparation_callback_runs_without_the_shared_actor_lock(self) -> None:
        acquired = []

        def cancel(expected) -> None:
            def take_lock() -> None:
                if self.coordinator.lock.acquire(timeout=1):
                    acquired.append(True)
                    self.coordinator.lock.release()

            thread = threading.Thread(target=take_lock)
            thread.start()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.cancel_preparation(expected)

        self.coordinator.cancel_fireplace = cancel
        self.claim()
        self.assertEqual([True], acquired)

    def test_captured_old_preparation_cannot_cancel_a_newer_one(self) -> None:
        def captured() -> str:
            previous = self.preparation_id
            self.preparation_id = "newer-preparation"
            return previous

        self.coordinator.fireplace_identity = captured
        self.claim()
        self.assertEqual([], self.cancelled)

    def ended_request(self) -> cast.CastRequest:
        self.opening()
        expected = backend.digest(self.native.file)
        self.native.file = None
        self.coordinator.native_event(
            {
                "event": "ended",
                "request_id": self.request.request_id,
                "session_id": self.request.session_id,
                "file_sha256": expected,
            },
            self.deadline,
        )
        return replace(
            self.request,
            request_id=str(uuid4()),
            command_id="e" * 64,
            parent_request_id=self.request.request_id,
        )

    def test_automatic_queue_cannot_replace_human_video_after_end_receipt(self) -> None:
        queued = self.ended_request()
        self.native.file = "newer-human-video.mkv"
        count = len(self.native.actors())
        with self.assertRaisesRegex(cast.CastRejected, "queue_parent_superseded"):
            self.coordinator.claim(queued, self.deadline)
        self.assertEqual("newer-human-video.mkv", self.native.file)
        self.assertEqual(count, len(self.native.actors()))

    def test_automatic_queue_cannot_cross_a_newer_power_intent(self) -> None:
        queued = self.ended_request()
        self.power.value = replace(self.power.value, revision="newer-on")
        with self.assertRaisesRegex(cast.CastRejected, "queue_parent_superseded"):
            self.coordinator.claim(queued, self.deadline)

    def test_automatic_queue_keeps_proven_parent_continuity_on_empty_native_player(
        self,
    ) -> None:
        queued = self.ended_request()
        lease = self.coordinator.claim(queued, self.deadline)
        self.assertTrue(self.coordinator.current(queued, lease, self.deadline))

    def test_explicit_phone_selection_can_replace_new_human_video(self) -> None:
        queued = self.ended_request()
        self.native.file = "newer-human-video.mkv"
        explicit = replace(queued, parent_request_id=None)
        lease = self.coordinator.claim(explicit, self.deadline)
        self.assertTrue(self.coordinator.current(explicit, lease, self.deadline))
        self.assertEqual("newer-human-video.mkv", self.native.file)
