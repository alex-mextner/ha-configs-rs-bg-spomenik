# Copyright (C) 2026 alex-mextner
"""Verify AirPlay HTTP admission and durable cancellation without device actors."""

from __future__ import annotations

import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_host_airplay as bridge  # noqa: E402 - standalone test discovery
from ha_youtube_cast import CastRejected  # noqa: E402

A = "0123456789abcdef"
B = "abcdef0123456789"


class Coordinator:
    """Expose actor boundaries; callbacks deliver real cross-request races."""

    def __init__(self) -> None:
        self.calls = []
        self.cancelled = set()
        self.during_activate = self.during_observe = None
        self.fail_reserve = self.fail_activate = False
        self.observe_status = "playing"
        self.control_error = None
        self.settlement_results = []
        self.settlement_default = "stopped"

    def reserve_airplay(self, session_id, url) -> str:
        self.calls.append(("reserve", session_id, url))
        if self.fail_reserve:
            message = "reservation_failed"
            raise CastRejected(message)
        return "lease-" + session_id

    def activate_airplay(self, session_id, lease, deadline) -> None:
        self.calls.append(("activate", session_id, lease, deadline))
        if self.during_activate:
            self.during_activate()
        if self.fail_activate:
            message = "activation_failed"
            raise CastRejected(message)
        self.calls.append(("activation_return", session_id))

    def observe_airplay(self, session_id, lease, deadline) -> str:
        self.calls.append(("observe", session_id, lease, deadline))
        if self.during_observe:
            self.during_observe()
        if self.control_error is not None:
            raise self.control_error
        return "cancelled" if session_id in self.cancelled else self.observe_status

    def control_airplay(self, session_id, lease, operation, deadline) -> str:
        self.calls.append((operation, session_id, lease, deadline))
        if self.control_error is not None:
            raise self.control_error
        return "playing"

    def cancel_airplay(self, session_id, lease) -> None:
        self.calls.append(("cancel", session_id, lease))
        self.cancelled.add(session_id)

    def settle_airplay(self, session_id, lease, deadline) -> str:
        self.calls.append(("settle", session_id, lease, deadline))
        return (
            self.settlement_results.pop(0)
            if self.settlement_results
            else self.settlement_default
        )


class AirplayBridgeTests(unittest.TestCase):
    """A stopped nonce cannot become a fresh power admission after delay or restart."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="airplay-bridge-")
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "airplay-sessions.json"
        self.jobs = []
        self.pauses = []
        self.coordinator = Coordinator()
        self.factories = 0
        self.now, self.monotonic = 2_000_000_000.0, 1000.0
        self.adapter = self.make()

    def factory(self) -> Coordinator:
        self.factories += 1
        return self.coordinator

    def make(self) -> bridge.AirplayBridge:
        result = bridge.AirplayBridge(
            self.factory,
            self.path,
            launch=self.jobs.append,
            timing=bridge.AirplayTiming(
                wall_clock=lambda: self.now,
                monotonic=lambda: self.monotonic,
                pause=self.pause,
            ),
        )
        self.addCleanup(result.close)
        return result

    def pause(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.monotonic += seconds

    @staticmethod
    def payload(operation: str, session_id: str = A) -> dict[str, str]:
        result = {"operation": operation, "session_id": session_id}
        if operation == "start":
            result["url"] = f"http://127.0.0.1:8798/airplay/{session_id}.ts"
        return result

    def act(self, operation: str, session_id: str = A) -> dict[str, str]:
        return self.adapter.action(self.payload(operation, session_id))

    def calls(self, operation: str) -> list[tuple[Any, ...]]:
        return [call for call in self.coordinator.calls if call[0] == operation]

    def run_jobs(self) -> None:
        while self.jobs:
            self.jobs.pop(0)()

    def test_unknown_stop_is_private_durable_and_never_constructs_coordinator(
        self,
    ) -> None:
        self.assertEqual(self.act("stop"), {"status": "cancelled", "session_id": A})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(
            json.loads(self.path.read_text())["sessions"][A]["status"], "cancelled"
        )
        self.assertEqual(self.act("start")["status"], "cancelled")
        restarted = self.make()
        self.assertEqual(restarted.action(self.payload("start"))["status"], "cancelled")
        self.assertEqual(self.factories, 0)
        self.assertEqual(self.coordinator.calls, [])
        self.assertEqual(self.jobs, [])

    def test_new_start_returns_before_actors_and_duplicate_does_not_reacquire(
        self,
    ) -> None:
        self.assertEqual(self.act("start"), {"status": "pending", "session_id": A})
        self.assertEqual([call[0] for call in self.coordinator.calls], ["reserve"])
        self.assertEqual(self.act("start")["status"], "pending")
        self.assertEqual(self.factories, 1)
        self.assertEqual(len(self.jobs), 1)
        self.run_jobs()
        self.assertEqual(len(self.calls("activate")), 1)
        self.assertEqual(self.act("status")["status"], "playing")
        self.assertEqual(self.act("start")["status"], "playing")
        self.assertEqual(self.factories, 1)

    def test_framed_transport_is_admitted_without_a_url_alias(self) -> None:
        payload = self.payload("start")
        payload["url"] = payload["url"].removesuffix(".ts") + ".flv"
        self.assertEqual(self.adapter.action(payload)["status"], "pending")
        self.assertEqual(self.calls("reserve"), [("reserve", A, payload["url"])])
        self.run_jobs()
        self.assertEqual(self.act("status")["status"], "playing")
        self.assertEqual(len(self.calls("activate")), 1)

    def test_stop_before_worker_fences_activation_before_async_cleanup(self) -> None:
        self.act("start")
        self.act("stop")
        self.assertEqual(
            [call[0] for call in self.coordinator.calls], ["reserve", "cancel"]
        )
        self.run_jobs()
        self.assertEqual(self.calls("activate"), [])
        self.assertEqual(len(self.calls("settle")), 1)
        before = list(self.coordinator.calls)
        self.assertEqual(self.act("status")["status"], "cancelled")
        self.assertEqual(self.coordinator.calls, before)

    def test_late_activation_completion_cannot_overwrite_stop(self) -> None:
        self.coordinator.during_activate = lambda: self.act("stop")
        self.act("start")
        self.run_jobs()
        self.assertEqual(self.act("status")["status"], "cancelled")
        operations = [call[0] for call in self.coordinator.calls]
        self.assertLess(
            operations.index("cancel"), operations.index("activation_return")
        )
        self.assertEqual(self.calls("observe"), [])
        self.assertEqual(self.act("start")["status"], "cancelled")

    def test_old_status_reply_cannot_replace_a_new_admission(self) -> None:
        self.act("start")
        self.run_jobs()
        self.coordinator.during_observe = lambda: self.act("start", B)
        self.assertEqual(self.act("status")["status"], "cancelled")
        self.coordinator.during_observe = None
        self.assertEqual(self.act("start", B)["status"], "pending")
        self.assertEqual(self.factories, 2)
        self.run_jobs()
        self.assertEqual(self.act("status", B)["status"], "playing")
        self.assertEqual(len(self.calls("activate")), 2)
        self.assertEqual(self.calls("cancel")[0][1], A)

    def test_new_reservation_failure_still_cleans_exact_previous_lease(self) -> None:
        self.act("start")
        self.run_jobs()
        self.coordinator.fail_reserve = True
        with self.assertRaisesRegex(CastRejected, "reservation_failed"):
            self.act("start", B)
        self.assertEqual(self.act("start", B)["status"], "failed")
        self.run_jobs()
        self.assertEqual([call[1] for call in self.calls("settle")], [A])
        self.assertEqual(self.act("status")["status"], "cancelled")

    def test_failed_activation_is_terminal_for_same_nonce(self) -> None:
        self.coordinator.fail_activate = True
        self.act("start")
        self.run_jobs()
        self.assertEqual(self.act("start")["status"], "failed")
        self.assertEqual(self.act("status")["status"], "failed")
        self.assertEqual(len(self.calls("activate")), 1)
        self.assertEqual(len(self.calls("cancel")), 1)
        self.assertEqual(len(self.calls("settle")), 1)
        self.assertEqual(self.calls("observe"), [])

    def test_expired_queued_activation_never_calls_power_coordinator(self) -> None:
        self.act("start")
        self.monotonic += bridge.ACTIVATION_TIMEOUT + 1
        self.run_jobs()
        self.assertEqual(self.calls("activate"), [])
        self.assertEqual(self.act("status")["status"], "failed")

    def test_restart_revokes_pending_nonce_without_reservation_or_actor(self) -> None:
        self.act("start")
        before = list(self.coordinator.calls)
        restarted = self.make()
        self.assertEqual(restarted.action(self.payload("start"))["status"], "cancelled")
        self.assertEqual(self.coordinator.calls, before)
        self.assertEqual(
            json.loads(self.path.read_text())["sessions"][A]["status"], "cancelled"
        )

    def test_tombstone_capacity_fails_closed_until_expiry(self) -> None:
        for number in range(bridge.MAX_SESSIONS):
            self.act("stop", f"{number:016x}")
        with self.assertRaisesRegex(CastRejected, "airplay_tombstone_capacity"):
            self.act("start")
        self.assertEqual(len(json.loads(self.path.read_text())["sessions"]), 256)
        self.assertEqual(self.factories, 0)
        self.now += bridge.TOMBSTONE_TTL + 1
        self.assertEqual(self.act("start")["status"], "pending")
        self.assertEqual(set(json.loads(self.path.read_text())["sessions"]), {A})

    def test_idle_and_unknown_controls_have_no_factory_jobs_or_state_write(
        self,
    ) -> None:
        for operation in ("status", "pause", "resume"):
            self.assertEqual(self.act(operation)["status"], "cancelled")
        self.adapter.close()
        self.assertEqual(self.factories, 0)
        self.assertEqual(self.jobs, [])
        self.assertFalse(self.path.exists())

    def test_controls_use_one_bounded_deadline_and_terminal_controls_are_local(
        self,
    ) -> None:
        self.act("start")
        self.run_jobs()
        for operation in ("status", "pause", "resume"):
            self.assertEqual(self.act(operation)["status"], "playing")
        for operation in ("observe", "pause", "resume"):
            self.assertEqual(self.calls(operation)[0][-1], self.monotonic + 2.5)
        self.act("stop")
        before = list(self.coordinator.calls)
        for operation in ("status", "pause", "resume"):
            self.assertEqual(self.act(operation)["status"], "cancelled")
        self.assertEqual(self.coordinator.calls, before)

    def test_close_fences_pending_job_before_it_can_activate(self) -> None:
        self.act("start")
        self.adapter.close()
        self.run_jobs()
        self.assertEqual(self.calls("activate"), [])
        self.assertEqual(len(self.calls("cancel")), 1)
        self.assertEqual(self.act("status")["status"], "cancelled")
        with self.assertRaisesRegex(CastRejected, "airplay_closed"):
            self.act("start", B)

    def test_exact_body_and_nonce_url_are_validated_before_factory(self) -> None:
        cases = [
            None,
            [],
            {},
            {"operation": [], "session_id": A},
            {"operation": "start", "session_id": A.upper(), "url": "invalid"},
            {**self.payload("status"), "url": self.payload("start")["url"]},
            {**self.payload("start"), "extra": True},
        ]
        cases.extend(
            {**self.payload("start"), "url": value}
            for value in (
                "http://localhost:8798/airplay/" + A + ".ts",
                self.payload("start")["url"] + "?session=other",
                "http://127.0.0.1:8798/airplay/" + B + ".ts",
            )
        )
        for payload in cases:
            with self.subTest(payload=payload), self.assertRaises(CastRejected):
                self.adapter.action(payload)
        self.assertEqual(self.factories, 0)
        self.assertEqual(self.coordinator.calls, [])
        self.assertFalse(self.path.exists())

    def test_corrupt_journal_disables_only_airplay_and_preserves_original_bytes(
        self,
    ) -> None:
        invalid = b'{"version":1,"sessions":BROKEN}\n'
        self.path.write_bytes(invalid)
        self.path.chmod(0o600)
        damaged = self.make()
        for operation in ("start", "stop", "status", "pause", "resume"):
            with (
                self.subTest(operation=operation),
                self.assertRaisesRegex(CastRejected, "airplay_state_unavailable"),
            ):
                damaged.action(self.payload(operation))
        self.assertEqual(self.path.read_bytes(), invalid)
        self.assertEqual(self.factories, 0)
        self.assertEqual(self.jobs, [])

    def test_uncertain_delivery_is_rechecked_then_settled_with_same_lease(self) -> None:
        self.act("start")
        self.run_jobs()
        self.coordinator.settlement_results = ["pending", "pending", "stopped"]
        self.act("stop")
        before = self.monotonic
        self.run_jobs()
        settlements = self.calls("settle")
        self.assertEqual(
            [(call[1], call[2]) for call in settlements], [(A, "lease-" + A)] * 3
        )
        self.assertEqual(self.pauses, [1.0, 1.0])
        self.assertEqual(
            [call[-1] for call in settlements],
            [before + 2.5, before + 3.5, before + 4.5],
        )
        self.assertEqual(self.act("start")["status"], "cancelled")
        self.assertEqual(len(self.calls("activate")), 1)

    def test_pending_cleanup_stops_at_ten_second_budget_without_reacquiring(
        self,
    ) -> None:
        self.act("start")
        self.run_jobs()
        self.coordinator.settlement_default = "pending"
        self.act("stop")
        before = self.monotonic
        self.run_jobs()
        self.assertEqual(len(self.calls("settle")), 10)
        self.assertLessEqual(self.monotonic - before, 10.0)
        self.assertTrue(all(call[-1] <= before + 10.0 for call in self.calls("settle")))
        self.assertEqual(len(self.calls("reserve")), 1)
        self.assertEqual(self.act("start")["status"], "cancelled")

    def test_superseded_cleanup_never_retries_or_disturbs_new_session(self) -> None:
        self.act("start")
        self.run_jobs()
        self.coordinator.settlement_default = "superseded"
        self.act("start", B)
        self.run_jobs()
        self.assertEqual([call[1] for call in self.calls("settle")], [A])
        self.assertEqual(self.pauses, [])
        self.assertEqual(self.act("status", B)["status"], "playing")

    def test_missing_native_video_expires_proof_grace_after_successful_activate(
        self,
    ) -> None:
        self.coordinator.observe_status = "pending"
        self.act("start")
        self.run_jobs()
        self.monotonic += bridge.PROOF_GRACE - 1
        self.assertEqual(self.act("status")["status"], "pending")
        self.monotonic += 2
        self.assertEqual(self.act("status")["status"], "failed")
        self.assertEqual(self.act("start")["status"], "failed")
        self.assertEqual(len(self.calls("activate")), 1)
        self.assertEqual(len(self.calls("cancel")), 1)
        self.run_jobs()
        self.assertEqual(len(self.calls("settle")), 1)

    def test_confirmed_playback_removes_initial_proof_deadline(self) -> None:
        self.act("start")
        self.run_jobs()
        self.assertEqual(self.act("status")["status"], "playing")
        self.monotonic += bridge.PROOF_GRACE + 1
        self.coordinator.observe_status = "pending"
        self.assertEqual(self.act("status")["status"], "pending")
        self.assertEqual(self.calls("cancel"), [])

    def test_unexpected_transport_error_is_terminal_before_retry_or_new_status(
        self,
    ) -> None:
        self.act("start")
        self.run_jobs()
        self.coordinator.control_error = OSError("synthetic native timeout")
        self.assertEqual(self.act("pause")["status"], "failed")
        before = list(self.coordinator.calls)
        self.assertEqual(self.act("status")["status"], "failed")
        self.assertEqual(self.act("start")["status"], "failed")
        self.assertEqual(self.coordinator.calls, before)
        self.assertEqual(len(self.calls("cancel")), 1)
        self.run_jobs()
        self.assertEqual(len(self.calls("settle")), 1)
