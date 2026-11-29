# Copyright (C) 2026 alex-mextner
"""Exercise the real asynchronous cast controller with an observed Kodi boundary."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_youtube_cast as cast  # noqa: E402 - standalone unittest discovery
import ha_youtube_cast_backend as backend  # noqa: E402 - standalone unittest discovery


class FakeHost:
    """Represent the bridge's guarded power/media boundary, including last-read races."""

    def __init__(self) -> None:
        self.available = True
        self.lease = ""
        self.deliveries = {}
        self.file = ""
        self.position = 0.0
        self.speed = 1
        self.audio = True
        self.natural_end = False
        self.ended_hash = None
        self.players_override = None
        self.calls: list[tuple[Any, ...]] = []
        self.takeover_before_mutation = False
        self.takeover_during_observation = False

    def ready(self) -> bool:
        return self.available

    def claim(self, request, deadline) -> str:
        self.calls.append(("claim", request.request_id))
        self.lease = request.request_id
        return self.lease

    def current(self, request, lease, deadline) -> bool:
        current = lease == self.lease == request.request_id
        row = self.deliveries.get(lease)
        if current and row and backend.digest(self.file) in row["hashes"]:
            row["matched"] = True
        return current

    def wake(self, request, lease, deadline) -> None:
        if not self.current(request, lease, deadline):
            cast.reject("intent_changed")
        self.calls.append(("wake", request.request_id))

    def cancel(self, request, lease) -> None:
        self.calls.append(("cancel", request.request_id))
        if self.lease == lease == request.request_id:
            self.lease = "cancelled"

    def ended(self, request, expected_file_sha256) -> bool:
        return self.natural_end and (
            self.ended_hash is None or self.ended_hash == expected_file_sha256
        )

    def mutate(  # noqa: PLR0913 - actual bridge binding signature
        self, request, lease, expected_file_sha256, method, params, *, deadline
    ) -> Any:
        if self.takeover_before_mutation:
            self.file = "human-replacement.mp4"
        cleanup = method == "Player.Stop" and lease in self.deliveries
        if not cleanup and not self.current(request, lease, deadline):
            cast.reject("intent_changed")
        if expected_file_sha256 is not None:
            actual = hashlib.sha256(self.file.encode()).hexdigest()
            if actual != expected_file_sha256:
                cast.reject("native_owner_changed")
        self.calls.append((method, params))
        if method == "Player.Open":
            self.file = backend.manifest_url(request.request_id)
            self.deliveries[lease] = {
                "hashes": [
                    backend.digest(self.file),
                    backend.digest(backend.adapter_url(request.request_id)),
                ],
                "matched": False,
            }
        elif method == "Player.PlayPause":
            self.speed = int(params["play"])
        elif method == "Player.Stop":
            self.file = ""
        return "OK"

    def settle(self, request, lease, deadline) -> str:
        row = self.deliveries.get(lease)
        if row is None:
            return "stopped"
        actual = backend.digest(self.file)
        if actual not in row["hashes"]:
            if not row["matched"]:
                return "pending"
            del self.deliveries[lease]
            return "superseded" if self.file else "stopped"
        row["matched"] = True
        self.mutate(
            request, lease, actual, "Player.Stop", {"playerid": 1}, deadline=deadline
        )
        if self.file:
            return "pending"
        del self.deliveries[lease]
        return "stopped"

    def rpc(self, method, params, deadline) -> Any:
        self.calls.append((method, params))
        if method == "Player.GetActivePlayers":
            if self.players_override is not None:
                return self.players_override
            return (
                [{"playerid": 1, "type": "video", "playertype": "internal"}]
                if self.file
                else []
            )
        if method == "Player.GetItem":
            return {"item": {"file": self.file, "title": "Fire"}}
        if method == "Player.GetProperties":
            whole = int(self.position)
            return {
                "time": {
                    "hours": 0,
                    "minutes": whole // 60,
                    "seconds": whole % 60,
                    "milliseconds": int((self.position - whole) * 1000),
                },
                "totaltime": {
                    "hours": 1,
                    "minutes": 0,
                    "seconds": 0,
                    "milliseconds": 0,
                },
                "speed": self.speed,
                "currentvideostream": {"width": 1920, "height": 1080, "codec": "h264"},
                "currentaudiostream": {"codec": "aac", "channels": 2}
                if self.audio
                else {},
            }
        if method == "Application.GetProperties":
            if self.takeover_during_observation:
                self.lease = "newer-human-intent"
            return {"volume": 80, "muted": True}
        raise AssertionError(method)


class HostBackendTests(unittest.TestCase):
    """Readiness and acknowledgements must never masquerade as a native owner."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="phone-backend-")
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "cast"
        self.host = FakeHost()
        self.jobs: list[Any] = []
        self.request = cast.CastRequest(
            str(uuid4()), str(uuid4()), "a" * 64, "L_LUpnjgPso", 0.0
        )
        self.controller = self.new_controller()

    def new_controller(self) -> backend.HostBackend:
        return backend.HostBackend(
            self.state, self.host, prepare=self.prepare, launch=self.jobs.append
        )

    def prepare(self, request, state, cancelled, deadline) -> dict[str, Any]:
        return {
            "file": backend.manifest_url(request.request_id),
            "open_file": backend.adapter_url(request.request_id),
            "title": "Fire",
        }

    def opened(self) -> cast.CastRequest:
        self.controller.start(self.request)
        self.jobs.pop(0)()
        return self.request

    def activate(self) -> cast.CastRequest:
        request = self.opened()
        self.host.position = 4.0
        self.assertEqual("pending", self.controller.observe(request).phase)
        self.host.position = 5.0
        proof = self.controller.observe(request)
        self.assertEqual("playing", proof.phase)
        self.assertTrue(proof.proof.progressing)
        return request

    def actor_calls(self) -> list[tuple[Any, ...]]:
        return [
            call
            for call in self.host.calls
            if call[0]
            in {
                "wake",
                "Player.Open",
                "Player.Stop",
                "Player.Seek",
                "Player.PlayPause",
                "Application.SetVolume",
                "Application.SetMute",
            }
        ]

    def test_idle_readiness_and_unknown_status_do_not_poll_or_wake_kodi(self) -> None:
        self.assertTrue(self.controller.ready())
        self.assertEqual("stopped", self.controller.observe(self.request).phase)
        self.assertEqual([], self.host.calls)

    def test_open_and_seek_use_kodi_absolute_time_schema(self) -> None:
        self.request = replace(self.request, start_seconds=3661.125)
        request = self.activate()
        opened = next(call for call in self.actor_calls() if call[0] == "Player.Open")
        self.assertEqual(opened[1]["options"]["repeat"], "off")
        self.assertEqual(
            {"hours": 1, "minutes": 1, "seconds": 1, "milliseconds": 125},
            opened[1]["options"]["resume"],
        )
        digest = self.controller.observe(request).proof.file_sha256
        self.controller.control(request, digest, "seek", 70.5)
        sought = next(call for call in self.actor_calls() if call[0] == "Player.Seek")
        self.assertEqual(
            {"time": {"hours": 0, "minutes": 1, "seconds": 10, "milliseconds": 500}},
            sought[1]["value"],
        )

    def test_open_ack_can_precede_old_player_disappearance(self) -> None:
        request = self.opened()
        self.host.file = "old-player-still-closing.mp4"
        self.assertEqual("pending", self.controller.observe(request).phase)
        self.host.file = backend.manifest_url(request.request_id)
        self.host.position = 2.0
        self.assertEqual("pending", self.controller.observe(request).phase)
        self.host.position = 3.0
        self.assertEqual("playing", self.controller.observe(request).phase)

    def test_invalid_durable_phase_does_not_enable_receiver(self) -> None:
        self.opened()
        path = self.state / "playback.json"
        value = json.loads(path.read_text())
        value["pending"]["phase"] = "invented"
        path.write_text(json.dumps(value))
        self.assertFalse(self.new_controller().ready())

    def test_missing_bridge_capability_rejects_before_claim(self) -> None:
        self.host.available = False
        with self.assertRaises(cast.CastRejected):
            self.controller.start(self.request)
        self.assertEqual([], self.host.calls)
        self.assertEqual([], self.jobs)

    def test_invalid_ids_or_nonfinite_start_never_claim(self) -> None:
        for change in (
            {"video_id": "../outside"},
            {"request_id": str(uuid4()).upper()},
            {"session_id": "not-a-uuid"},
            {"command_id": "short"},
            {"start_seconds": float("nan")},
        ):
            with (
                self.subTest(change=change),
                self.assertRaises((ValueError, cast.CastRejected)),
            ):
                self.controller.start(replace(self.request, **change))
        self.assertEqual([], self.host.calls)

    def test_replayed_request_after_restart_does_not_wake_twice(self) -> None:
        self.opened()
        count = len(self.actor_calls())
        reloaded = self.new_controller()
        reloaded.start(self.request)
        self.assertEqual(count, len(self.actor_calls()))
        self.assertEqual([], self.jobs)

    def test_open_ack_and_static_clock_do_not_give_control(self) -> None:
        request = self.opened()
        for _ in range(3):
            self.assertEqual("pending", self.controller.observe(request).phase)
        with self.assertRaises(cast.CastRejected):
            self.controller.control(request, "b" * 64, "pause", None)
        self.assertEqual(["wake", "Player.Open"], [c[0] for c in self.actor_calls()])

    def test_advancing_video_without_audio_does_not_give_ownership(self) -> None:
        request = self.opened()
        self.host.audio = False
        self.controller.observe(request)
        self.host.position = 4.0
        self.assertEqual("pending", self.controller.observe(request).phase)

    def test_exact_source_progress_proves_media_and_preserves_sound_settings(
        self,
    ) -> None:
        request = self.activate()
        observed = self.controller.observe(request)
        self.assertEqual(request.video_id, observed.proof.video_id)
        self.assertEqual(request.request_id, observed.proof.request_id)
        self.assertEqual(1920, observed.proof.width)
        self.assertEqual("aac", observed.proof.audio_codec)
        self.assertEqual((80, True), (observed.proof.volume, observed.proof.muted))
        self.assertFalse(
            any(c[0].startswith("Application.Set") for c in self.actor_calls())
        )

    def test_paused_owned_item_keeps_seek_and_resume_controls(self) -> None:
        request = self.activate()
        digest = self.controller.observe(request).proof.file_sha256
        self.controller.control(request, digest, "pause", None)
        self.assertEqual("paused", self.controller.observe(request).phase)
        self.controller.control(request, digest, "seek", 40.0)
        self.controller.control(request, digest, "resume", None)
        self.assertTrue(any(call[0] == "Player.Seek" for call in self.actor_calls()))
        self.assertEqual(1, self.host.speed)

    def test_new_native_item_revokes_without_stopping_it(self) -> None:
        request = self.activate()
        digest = self.controller.observe(request).proof.file_sha256
        self.host.file = "new-human-media.mp4"
        with self.assertRaises(cast.CastRejected):
            self.controller.control(request, digest, "stop", None)
        self.assertEqual("new-human-media.mp4", self.host.file)
        self.assertFalse(any(call[0] == "Player.Stop" for call in self.actor_calls()))

    def test_last_instant_identity_change_is_checked_at_mutation_boundary(self) -> None:
        request = self.activate()
        digest = self.controller.observe(request).proof.file_sha256
        self.host.takeover_before_mutation = True
        with self.assertRaises(cast.CastRejected):
            self.controller.control(request, digest, "pause", None)
        self.assertFalse(
            any(call[0] == "Player.PlayPause" for call in self.actor_calls())
        )

    def test_newer_intent_during_observation_cannot_promote_pending_owner(self) -> None:
        request = self.opened()
        self.host.position = 2.0
        self.assertEqual("pending", self.controller.observe(request).phase)
        self.host.position = 3.0
        self.host.takeover_during_observation = True
        self.assertEqual("superseded", self.controller.observe(request).phase)
        value = json.loads((self.state / "playback.json").read_text())
        self.assertIsNone(value["active"])

    def test_cancelled_preparation_cannot_late_open_or_wake(self) -> None:
        self.controller.start(self.request)
        self.controller.cancel(self.request)
        self.jobs.pop(0)()
        self.assertEqual([], self.actor_calls())

    def test_new_power_intent_cancels_before_wake(self) -> None:
        self.controller.start(self.request)
        self.host.lease = "external-newer-intent"
        self.jobs.pop(0)()
        self.assertEqual([], self.actor_calls())

    def test_failed_replacement_retains_durable_active_identity(self) -> None:
        active = self.activate()
        replacement = replace(active, request_id=str(uuid4()), command_id="b" * 64)
        self.controller.start(replacement)
        self.controller.cancel(replacement)
        value = json.loads((self.state / "playback.json").read_text())
        self.assertEqual(active.request_id, value["active"]["request"]["request_id"])
        self.assertEqual(backend.manifest_url(active.request_id), self.host.file)
        self.assertFalse(any(call[0] == "Player.Stop" for call in self.actor_calls()))

    def test_corrupt_or_nonprivate_state_fails_closed(self) -> None:
        self.state.joinpath("playback.json").write_text("{broken")
        self.assertFalse(self.new_controller().ready())
        self.state.joinpath("playback.json").write_text("{}")
        self.state.joinpath("playback.json").chmod(0o644)
        self.assertFalse(self.new_controller().ready())

    def test_absent_player_is_not_natural_end_without_native_event(self) -> None:
        request = self.activate()
        self.host.file = ""
        clock = [1000.0]
        with patch.object(backend, "time", SimpleNamespace(monotonic=lambda: clock[0])):
            self.assertEqual("pending", self.controller.observe(request).phase)
            clock[0] += backend.END_EVENT_GRACE + 1
            self.assertEqual("stopped", self.controller.observe(request).phase)

    def test_native_end_proof_can_authorize_owned_queue_continuation(self) -> None:
        request = self.activate()
        self.host.natural_end = True
        self.host.file = ""
        self.assertEqual("ended", self.controller.observe(request).phase)
        child = replace(
            request,
            request_id=str(uuid4()),
            command_id="c" * 64,
            parent_request_id=request.request_id,
        )
        self.controller.start(child)
        self.jobs.pop(0)()
        self.assertEqual(backend.manifest_url(child.request_id), self.host.file)

    def test_forged_queue_parent_cannot_claim_media(self) -> None:
        child = replace(self.request, parent_request_id=str(uuid4()))
        with self.assertRaises(cast.CastRejected):
            self.controller.start(child)
        self.assertEqual([], self.host.calls)

    def test_cancel_pending_also_fences_shared_intent_before_worker_can_wake(
        self,
    ) -> None:
        self.controller.start(self.request)
        self.controller.cancel(self.request)
        self.assertEqual("cancelled", self.host.lease)
        self.jobs.pop(0)()
        self.assertEqual([], self.actor_calls())

    def test_external_or_multiple_players_cannot_gain_phone_ownership(self) -> None:
        for players in (
            [{"playerid": 1, "type": "video", "playertype": "external"}],
            [{"playerid": 1, "type": "video"}],
            [
                {"playerid": 1, "type": "video", "playertype": "internal"},
                {"playerid": 0, "type": "audio", "playertype": "internal"},
            ],
        ):
            with self.subTest(players=players):
                self.setUp()
                self.opened()
                self.host.players_override = players
                self.host.position = 4
                first = self.controller.observe(self.request)
                self.host.position = 5
                second = self.controller.observe(self.request)
                self.assertIsNone(first.proof)
                self.assertIsNone(second.proof)
                self.assertNotEqual("playing", second.phase)

    def test_natural_end_uses_actual_adapter_item_hash_when_kodi_retains_plugin_uri(
        self,
    ) -> None:
        request = self.opened()
        self.host.file = backend.adapter_url(request.request_id)
        self.host.position = 4
        self.assertEqual("pending", self.controller.observe(request).phase)
        self.host.position = 5
        self.assertEqual("playing", self.controller.observe(request).phase)
        self.host.ended_hash = backend.digest(self.host.file)
        self.host.natural_end = True
        self.host.file = ""
        self.assertEqual("ended", self.controller.observe(request).phase)

    def test_valid_cold_wake_after_one_hundred_seconds_still_opens_and_proves_video(
        self,
    ) -> None:
        clock = [1000.0]
        original = self.host.wake

        def cold_wake(request, lease, deadline) -> None:
            clock[0] += 110
            original(request, lease, deadline)

        self.host.wake = cold_wake
        with patch.object(backend, "time", SimpleNamespace(monotonic=lambda: clock[0])):
            self.opened()
            self.assertEqual(
                ["wake", "Player.Open"], [call[0] for call in self.actor_calls()]
            )
            self.host.position = 4
            self.assertEqual("pending", self.controller.observe(self.request).phase)
            self.host.position = 5
            self.assertEqual("playing", self.controller.observe(self.request).phase)

    def test_shutdown_fences_pending_without_open_or_power(self) -> None:
        self.controller.start(self.request)
        self.controller.close()
        self.jobs.pop(0)()
        self.assertFalse(self.controller.ready())
        self.assertEqual(self.actor_calls(), [])

    def test_shutdown_preserves_active_media_and_manifest_receipt(self) -> None:
        self.activate()
        active = self.controller.record["active"].copy()
        self.host.calls.clear()
        self.controller.close()
        self.assertEqual(self.controller.record["active"], active)
        self.assertEqual(self.actor_calls(), [])

    def test_correlated_end_can_arrive_after_first_empty_native_poll(self) -> None:
        request = self.activate()
        self.host.ended_hash = backend.digest(self.host.file)
        self.host.file = ""
        self.assertEqual("pending", self.controller.observe(request).phase)
        self.host.natural_end = True
        self.assertEqual("ended", self.controller.observe(request).phase)

    def test_foreign_playback_during_end_grace_does_not_advance_queue(self) -> None:
        request = self.activate()
        self.host.file = ""
        self.assertEqual("pending", self.controller.observe(request).phase)
        self.host.file = "http://unrelated.invalid/rain.mp4"
        self.assertEqual("superseded", self.controller.observe(request).phase)
