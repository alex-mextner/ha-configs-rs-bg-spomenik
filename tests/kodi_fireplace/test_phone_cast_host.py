# Copyright (C) 2026 alex-mextner
"""Exercise the concrete native guard without inventing a bridge intent lease."""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from typing import Any, override
from uuid import uuid4

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_youtube_cast as cast  # noqa: E402 - standalone unittest discovery
import ha_youtube_cast_backend as backend  # noqa: E402 - standalone unittest discovery
import ha_youtube_cast_host as binding  # noqa: E402 - standalone unittest discovery


class Coordinator(binding.MediaCoordinator):
    """An explicit injected seam; the production bridge still has to implement it."""

    def __init__(self) -> None:
        self.available = True
        self.lease = ""
        self.checks = 0
        self.reject_check = 0
        self.calls = []
        self.ended_event = False

    def ready(self) -> bool:
        return self.available

    def claim(self, request, deadline) -> str:
        self.lease = request.request_id
        self.calls.append(("claim", request.request_id))
        return self.lease

    def current(self, request, lease, deadline) -> bool:
        self.checks += 1
        return (
            lease == self.lease == request.request_id
            and self.checks != self.reject_check
        )

    def wake(self, request, lease, deadline) -> None:
        self.calls.append(("wake", request.request_id))

    def cancel(self, request, lease) -> None:
        self.calls.append(("cancel", request.request_id))
        if self.lease == lease:
            self.lease = ""

    @override
    def mutate(self, request, lease, expected, method, params, *, deadline) -> Any:
        self.calls.append((method, expected, params))
        return "OK"

    def ended(self, request, expected) -> bool:
        self.calls.append(("ended", request.request_id, expected))
        return self.ended_event


class NativeGuardCases(unittest.TestCase):
    """Reject foreign controls and unbound startup before actor dispatch."""

    def setUp(self) -> None:
        self.request = cast.CastRequest(
            str(uuid4()), str(uuid4()), "a" * 64, "L_LUpnjgPso", 0.0
        )
        self.coordinator = Coordinator()
        self.file = backend.manifest_url(self.request.request_id)
        self.players = [{"playerid": 1, "type": "video", "playertype": "internal"}]
        self.reads = []
        self.host = binding.GuardedHostBinding(self.rpc, coordinator=self.coordinator)
        self.deadline = time.monotonic() + 5
        self.lease = self.host.claim(self.request, self.deadline)
        self.expected = backend.digest(self.file)

    def rpc(self, method, params, deadline) -> Any:
        self.reads.append((method, params))
        if method == "Player.GetActivePlayers":
            return self.players
        if method == "Player.GetItem":
            return {"item": {"file": self.file}}
        raise AssertionError(method)

    def test_unbound_service_is_not_ready_and_cannot_claim_or_wake(self) -> None:
        host = binding.GuardedHostBinding(self.rpc)
        self.assertFalse(host.ready())
        for action in (
            lambda: host.claim(self.request, self.deadline),
            lambda: host.wake(self.request, "lease", self.deadline),
        ):
            with self.assertRaises(cast.CastRejected):
                action()
        self.assertEqual([], self.reads)

    def test_unready_coordinator_cannot_wake(self) -> None:
        self.coordinator.available = False
        self.assertFalse(self.host.ready())
        with self.assertRaises(cast.CastRejected):
            self.host.wake(self.request, self.lease, self.deadline)
        self.assertFalse(any(call[0] == "wake" for call in self.coordinator.calls))

    def test_wake_requires_current_explicit_request(self) -> None:
        self.coordinator.lease = "newer-intent"
        with self.assertRaises(cast.CastRejected):
            self.host.wake(self.request, self.lease, self.deadline)
        self.assertFalse(any(call[0] == "wake" for call in self.coordinator.calls))

    def test_matching_paused_item_can_receive_controls_without_progress_polling(
        self,
    ) -> None:
        self.host.mutate(
            self.request,
            self.lease,
            self.expected,
            "Player.PlayPause",
            {"playerid": 1, "play": True},
            deadline=self.deadline,
        )
        self.assertEqual("Player.PlayPause", self.coordinator.calls[-1][0])
        self.assertEqual(self.expected, self.coordinator.calls[-1][1])
        self.assertEqual(
            ["Player.GetActivePlayers", "Player.GetItem"],
            [call[0] for call in self.reads],
        )

    def test_matching_native_item_accepts_each_public_control(self) -> None:
        for method, params in (
            ("Player.Seek", {"playerid": 1, "value": {"time": backend.kodi_time(10)}}),
            ("Player.Stop", {"playerid": 1}),
            ("Application.SetVolume", {"volume": 20}),
            ("Application.SetMute", {"mute": False}),
        ):
            with self.subTest(method=method):
                self.reads.clear()
                self.host.mutate(
                    self.request,
                    self.lease,
                    self.expected,
                    method,
                    params,
                    deadline=self.deadline,
                )
                self.assertEqual(
                    (method, self.expected, params), self.coordinator.calls[-1]
                )
                self.assertIn("Player.GetItem", [name for name, *_ in self.reads])

    def test_foreign_file_blocks_pause_seek_stop_and_global_sound_controls(
        self,
    ) -> None:
        self.file = "human-replacement.mkv"
        controls = (
            ("Player.PlayPause", {"playerid": 1, "play": False}),
            ("Player.Seek", {"playerid": 1, "value": {"time": backend.kodi_time(10)}}),
            ("Player.Stop", {"playerid": 1}),
            ("Application.SetVolume", {"volume": 20}),
            ("Application.SetMute", {"mute": False}),
        )
        for method, params in controls:
            self.reads.clear()
            with self.subTest(method=method), self.assertRaises(cast.CastRejected):
                self.host.mutate(
                    self.request,
                    self.lease,
                    self.expected,
                    method,
                    params,
                    deadline=self.deadline,
                )
            self.assertIn("Player.GetItem", [name for name, *_ in self.reads])
        self.assertEqual(["claim"], [call[0] for call in self.coordinator.calls])

    def test_new_intent_during_native_read_blocks_mutation(self) -> None:
        self.coordinator.reject_check = self.coordinator.checks + 2
        with self.assertRaises(cast.CastRejected):
            self.host.mutate(
                self.request,
                self.lease,
                self.expected,
                "Player.Stop",
                {"playerid": 1},
                deadline=self.deadline,
            )
        self.assertEqual(
            [name for name, *_ in self.reads],
            ["Player.GetActivePlayers", "Player.GetItem"],
        )
        self.assertEqual(["claim"], [call[0] for call in self.coordinator.calls])

    def test_external_or_multiple_players_do_not_receive_global_controls(self) -> None:
        for players in (
            [],
            [{"playerid": 0, "type": "audio"}],
            [{"playerid": 1, "type": "video", "playertype": "external"}],
            [*self.players, {"playerid": 0, "type": "audio"}],
        ):
            with self.subTest(players=players):
                self.players = players
                with self.assertRaises(cast.CastRejected):
                    self.host.mutate(
                        self.request,
                        self.lease,
                        self.expected,
                        "Application.SetMute",
                        {"mute": True},
                        deadline=self.deadline,
                    )
        self.assertEqual(["claim"], [call[0] for call in self.coordinator.calls])

    def test_open_accepts_only_request_bound_adapter_and_absolute_start_time(
        self,
    ) -> None:
        params = {
            "item": {"file": backend.adapter_url(self.request.request_id)},
            "options": {"resume": backend.kodi_time(0), "repeat": "off"},
        }
        self.host.mutate(
            self.request,
            self.lease,
            None,
            "Player.Open",
            params,
            deadline=self.deadline,
        )
        self.assertEqual(("Player.Open", None, params), self.coordinator.calls[-1])
        self.assertEqual([], self.reads)
        params["item"]["file"] = "https://example.com/arbitrary.mp4"
        with self.assertRaises(cast.CastRejected):
            self.host.mutate(
                self.request,
                self.lease,
                None,
                "Player.Open",
                params,
                deadline=self.deadline,
            )

    def test_open_rejects_another_request_alias_or_repeat_options(self) -> None:
        original = {
            "item": {"file": backend.adapter_url(self.request.request_id)},
            "options": {"resume": backend.kodi_time(0), "repeat": "off"},
        }
        changes = (
            {"item": {"file": backend.adapter_url(str(uuid4()))}},
            {"item": {"file": backend.adapter_url(self.request.request_id) + "&x=1"}},
            {"item": {"file": backend.manifest_url(self.request.request_id)}},
            {"options": {**original["options"], "repeat": "one"}},
            {"options": {**original["options"], "repeat": "all"}},
            {"options": {**original["options"], "unexpected": True}},
        )
        for change in changes:
            with self.subTest(change=change), self.assertRaises(cast.CastRejected):
                self.host.mutate(
                    self.request,
                    self.lease,
                    None,
                    "Player.Open",
                    original | change,
                    deadline=self.deadline,
                )
        self.assertEqual(["claim"], [call[0] for call in self.coordinator.calls])

    def test_read_transport_rejects_actor_methods(self) -> None:
        with self.assertRaises(cast.CastRejected):
            self.host.rpc("Player.Open", {"item": {"file": "elsewhere"}}, self.deadline)
        self.assertEqual([], self.reads)

    def test_expired_request_never_reaches_coordinator_actor(self) -> None:
        with self.assertRaises(cast.CastRejected):
            self.host.mutate(
                self.request,
                self.lease,
                self.expected,
                "Player.Stop",
                {"playerid": 1},
                deadline=time.monotonic() - 1,
            )
        self.assertEqual(["claim"], [call[0] for call in self.coordinator.calls])

    def test_native_absence_is_not_relabelled_as_natural_end(self) -> None:
        self.players = []
        self.assertFalse(self.host.ended(self.request, self.expected))
        self.assertEqual([], self.reads)
        self.coordinator.ended_event = True
        self.assertTrue(self.host.ended(self.request, self.expected))

    def test_malformed_open_shapes_are_rejected_without_actor_dispatch(self) -> None:
        for changes in (
            {
                "item": {"file": backend.adapter_url(self.request.request_id)},
                "options": None,
            },
            {
                "item": {"file": backend.adapter_url(self.request.request_id)},
                "options": "resume",
            },
            {
                "item": {"file": backend.adapter_url(self.request.request_id)},
                "options": {
                    "repeat": "off",
                    "resume": {
                        "hours": False,
                        "minutes": 0,
                        "seconds": 0,
                        "milliseconds": 0,
                    },
                },
            },
        ):
            with self.subTest(params=changes), self.assertRaises(cast.CastRejected):
                self.host.mutate(
                    self.request,
                    self.lease,
                    None,
                    "Player.Open",
                    changes,
                    deadline=self.deadline,
                )
        self.assertEqual(["claim"], [call[0] for call in self.coordinator.calls])

    def test_seek_time_and_boolean_volume_are_not_accepted_as_native_controls(
        self,
    ) -> None:
        for method, params in (
            (
                "Player.Seek",
                {
                    "playerid": 1,
                    "value": {
                        "time": {
                            "hours": 10000,
                            "minutes": 0,
                            "seconds": 0,
                            "milliseconds": 0,
                        }
                    },
                },
            ),
            (
                "Player.Seek",
                {"playerid": True, "value": {"time": backend.kodi_time(10)}},
            ),
            ("Application.SetVolume", {"volume": True}),
            ("Application.SetMute", {"mute": 1}),
        ):
            with self.subTest(method=method), self.assertRaises(cast.CastRejected):
                self.host.mutate(
                    self.request,
                    self.lease,
                    self.expected,
                    method,
                    params,
                    deadline=self.deadline,
                )
        self.assertEqual(["claim"], [call[0] for call in self.coordinator.calls])
        self.assertEqual([], self.reads)

    def test_untyped_or_unknown_native_player_cannot_authorize_controls(self) -> None:
        for player in (
            {"playerid": True, "type": "video", "playertype": "internal"},
            {"playerid": 1, "type": "video"},
            {"playerid": 1, "type": "video", "playertype": "remote"},
        ):
            with self.subTest(player=player), self.assertRaises(cast.CastRejected):
                self.players = [player]
                self.host.mutate(
                    self.request,
                    self.lease,
                    self.expected,
                    "Player.Stop",
                    {"playerid": 1},
                    deadline=self.deadline,
                )
        self.assertEqual(["claim"], [call[0] for call in self.coordinator.calls])

    def test_nonfinite_deadline_does_not_reach_native_or_coordinator(self) -> None:
        for deadline in (float("nan"), float("inf"), True):
            with self.subTest(deadline=deadline), self.assertRaises(cast.CastRejected):
                self.host.mutate(
                    self.request,
                    self.lease,
                    self.expected,
                    "Player.Stop",
                    {"playerid": 1},
                    deadline=deadline,
                )
        self.assertEqual(["claim"], [call[0] for call in self.coordinator.calls])
        self.assertEqual([], self.reads)
