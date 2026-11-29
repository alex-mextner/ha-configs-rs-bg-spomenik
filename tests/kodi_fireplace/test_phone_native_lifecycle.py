# Copyright (C) 2026 alex-mextner
"""Reproduce native-review ownership failures through real coordinator boundaries."""

from __future__ import annotations

import sys
import time
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_youtube_cast_backend as backend  # noqa: E402 - standalone discovery
import test_airplay_coordinator as airplay_fixture  # noqa: E402
import test_phone_real_fireplace as real_fixture  # noqa: E402

LIFECYCLE_SESSIONS = 12


class NativeLifecycleReviewTests(unittest.TestCase):
    """Exercise normal completed deliveries without discarding uncertain Opens."""

    def setUp(self) -> None:
        self.real = real_fixture.RealFireplacePhoneTests("runTest")
        self.addCleanup(self.real.doCleanups)
        self.real.setUp()

    def test_more_than_eight_explicit_fireplace_deliveries_remain_usable(self) -> None:
        fixture = self.real
        for index in range(LIFECYCLE_SESSIONS):
            with self.subTest(index=index):
                result = fixture.start_fireplace(f"explicit-{index}")
                self.assertEqual(result["state"], "playing")
                self.assertIsNotNone(fixture.kodi.file)
        self.assertEqual(
            sum(name == "Player.Open" for name, _ in fixture.kodi.calls),
            LIFECYCLE_SESSIONS,
        )
        self.assertLessEqual(len(fixture.binding.coordinator.record["deliveries"]), 2)

    def test_more_than_eight_manually_ended_fireplaces_remain_usable(self) -> None:
        fixture = self.real
        for index in range(LIFECYCLE_SESSIONS):
            with self.subTest(index=index):
                self.assertEqual(
                    fixture.start_fireplace(f"manual-{index}")["state"], "playing"
                )
                fixture.kodi.file, fixture.kodi.speed = None, 0
                fixture.fireplace().observe()
        self.assertLessEqual(len(fixture.binding.coordinator.record["deliveries"]), 2)

    def _activate_phone(self) -> None:
        fixture = self.real
        fixture.phone.start(fixture.request)
        fixture.jobs.pop()()
        fixture.kodi.started -= 1
        self.assertEqual(fixture.phone.observe(fixture.request).phase, "pending")
        fixture.kodi.started -= 1
        self.assertEqual(fixture.phone.observe(fixture.request).phase, "playing")

    def test_real_ha_read_outage_does_not_revoke_active_phone(self) -> None:
        fixture = self.real
        self._activate_phone()
        original = fixture.power.snapshot

        def unavailable(_deadline) -> None:
            real_fixture.cast.reject("power_unavailable")

        fixture.power.snapshot = unavailable
        fixture.kodi.calls.clear()
        self.assertEqual(fixture.phone.observe(fixture.request).phase, "pending")
        self.assertIsNotNone(fixture.phone.record["active"])
        self.assertFalse(any(name == "Player.Stop" for name, _ in fixture.kodi.calls))
        fixture.power.snapshot = original
        self.assertEqual(fixture.phone.observe(fixture.request).phase, "playing")

    def test_manifest_eof_matches_the_observed_plugin_alias_and_allows_queue(
        self,
    ) -> None:
        fixture = self.real
        self._activate_phone()
        coordinator = fixture.binding.coordinator
        self.assertEqual(
            fixture.kodi.file, backend.adapter_url(fixture.request.request_id)
        )
        fixture.kodi.file, fixture.kodi.speed = None, 0
        coordinator.native_event(
            {
                "event": "ended",
                "request_id": fixture.request.request_id,
                "session_id": fixture.request.session_id,
                "file_sha256": backend.digest(
                    backend.manifest_url(fixture.request.request_id)
                ),
            },
            time.monotonic() + 5,
        )
        self.assertEqual(fixture.phone.observe(fixture.request).phase, "ended")
        fixture.phone.cancel(fixture.request)
        self.assertEqual(coordinator.record["phase"], "ended")
        child = replace(
            fixture.request,
            request_id=str(uuid4()),
            command_id="d" * 64,
            parent_request_id=fixture.request.request_id,
        )
        fixture.phone.start(child)
        self.assertEqual(fixture.phone.record["pending"]["request"], asdict(child))

    def test_unmatched_dispatch_is_retained_when_the_player_is_still_empty(
        self,
    ) -> None:
        fixture = self.real
        coordinator = fixture.binding.coordinator
        request = fixture.request
        deadline = time.monotonic() + 5
        lease = coordinator.claim(request, deadline)
        coordinator.wake(request, lease, deadline)
        raw = coordinator.raw_rpc

        def delayed_open(method, params, limit) -> Any:
            return "OK" if method == "Player.Open" else raw(method, params, limit)

        coordinator.raw_rpc = delayed_open
        coordinator.mutate(
            request,
            lease,
            None,
            "Player.Open",
            {"item": {"file": backend.adapter_url(request.request_id)}},
            deadline=deadline,
        )
        coordinator.cancel(request, lease)
        self.assertIsNone(fixture.kodi.file)
        self.assertEqual(coordinator.settle(request, lease, deadline), "pending")
        self.assertEqual(len(coordinator.record["deliveries"]), 1)
        self.assertFalse(coordinator.record["deliveries"][0]["matched"])


class NativeAirplayTransitionReviewTests(unittest.TestCase):
    """An old exact cleanup may remove its baseline but never accept a foreign one."""

    def setUp(self) -> None:
        self.fixture = airplay_fixture.AirplayCoordinatorTests("runTest")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.on()

    def _phone(self) -> tuple[Any, str]:
        fixture = self.fixture
        request = airplay_fixture.CastRequest(
            str(uuid4()), str(uuid4()), "b" * 64, "L_LUpnjgPso", 0
        )
        lease = fixture.coordinator.claim(request, fixture.deadline)
        return request, lease

    def test_old_airplay_stop_allows_the_exact_new_phone_baseline_to_become_idle(
        self,
    ) -> None:
        fixture = self.fixture
        old = fixture.playing()
        request, lease = self._phone()
        self.assertEqual(
            fixture.coordinator.settle_airplay(
                airplay_fixture.SESSION, old, fixture.deadline
            ),
            "stopped",
        )
        self.assertIsNone(fixture.native.file)
        fixture.coordinator.wake(request, lease, fixture.deadline)
        fixture.coordinator.mutate(
            request,
            lease,
            None,
            "Player.Open",
            {"item": {"file": backend.adapter_url(request.request_id)}},
            deadline=fixture.deadline,
        )
        self.assertEqual(fixture.native.file, backend.adapter_url(request.request_id))

    def test_cleanup_never_adopts_a_new_foreign_native_file(self) -> None:
        fixture = self.fixture
        old = fixture.playing()
        request, lease = self._phone()
        fixture.native.file = "human-new-movie.mp4"
        fixture.native.calls.clear()
        self.assertEqual(
            fixture.coordinator.settle_airplay(
                airplay_fixture.SESSION, old, fixture.deadline
            ),
            "superseded",
        )
        with self.assertRaises(airplay_fixture.CastRejected):
            fixture.coordinator.wake(request, lease, fixture.deadline)
        self.assertEqual(fixture.native.actors(), [])
        self.assertEqual(fixture.native.file, "human-new-movie.mp4")

    def test_confirmed_cleanup_does_not_override_a_new_power_revision(self) -> None:
        fixture = self.fixture
        old = fixture.playing()
        request, lease = self._phone()
        fixture.coordinator.settle_airplay(
            airplay_fixture.SESSION, old, fixture.deadline
        )
        fixture.power.value = replace(fixture.power.value, revision="new-human-power")
        fixture.native.calls.clear()
        with self.assertRaises(airplay_fixture.CastRejected):
            fixture.coordinator.wake(request, lease, fixture.deadline)
        self.assertEqual(fixture.native.actors(), [])

    def test_pause_before_airplay_activation_is_pending_and_keeps_the_reservation(
        self,
    ) -> None:
        fixture = self.fixture
        lease = fixture.coordinator.reserve_airplay(
            airplay_fixture.SESSION, airplay_fixture.URL
        )
        self.assertEqual(
            fixture.coordinator.control_airplay(
                airplay_fixture.SESSION, lease, "pause", fixture.deadline
            ),
            "pending",
        )
        self.assertEqual(fixture.coordinator.record["phase"], "reserved")
        self.assertEqual(fixture.native.actors(), [])
