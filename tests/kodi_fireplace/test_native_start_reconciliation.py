# Copyright (C) 2026 alex-mextner
"""Keep a real native started callback across a transient observation outage."""

from __future__ import annotations

import json
import threading
from typing import Any
from unittest.mock import patch

import test_rotation as fixtures
import test_runtime_review as runtime


class NativeStartReconciliationTests(fixtures.FixtureBase):
    """Use the actual worker, native event queue and owner observation together."""

    multi = fixtures.RotationCases.multi
    wait_for = runtime.RuntimeReviewTests.wait_for

    def begin(self, on_fault=lambda _controller, _identity: None) -> tuple[Any, dict]:
        """Inject one wire read failure specifically while the real callback runs."""
        controller = self.multi(auto_monitor=True)
        result = controller.start("single-native-start")
        self.assertEqual(result["state"], "playing")
        identity = dict(controller._active)
        native = controller._rpc
        started = controller._started_event
        observe = controller.observe
        evidence = {
            "identity": identity,
            "callback_active": False,
            "callback_count": 0,
            "observations": 0,
            "failed": threading.Event(),
            "handled": threading.Event(),
            "observed": threading.Event(),
        }

        def rpc(method, params, deadline) -> Any:
            if (
                method == "Player.GetProperties"
                and evidence["callback_active"]
                and not evidence["failed"].is_set()
            ):
                evidence["failed"].set()
                on_fault(controller, identity)
                message = "fixture temporary native properties read outage"
                raise ValueError(message)
            return native(method, params, deadline)

        def callback(current, payload) -> Any:
            # These wrappers only place the fault at the actual callback boundary.
            # They never drain events, synthesize proof or change controller flags.
            evidence["callback_count"] += 1
            evidence["callback_active"] = True
            try:
                return started(current, payload)
            finally:
                evidence["callback_active"] = False
                evidence["handled"].set()

        def observation() -> Any:
            try:
                return observe()
            finally:
                if evidence["failed"].is_set():
                    evidence["observations"] += 1
                    evidence["observed"].set()

        for attribute, replacement in (
            ("_rpc", rpc),
            ("_started_event", callback),
            ("observe", observation),
        ):
            wrapper = patch.object(controller, attribute, side_effect=replacement)
            wrapper.start()
            self.addCleanup(wrapper.stop)
        self.assertTrue(
            controller.native_event(runtime.event(identity, "started"))["accepted"]
        )
        self.assertTrue(evidence["failed"].wait(2), "real callback did not reach RPC")
        self.assertTrue(evidence["handled"].wait(2), "real callback did not return")
        return controller, evidence

    def mutations(self) -> list[str]:
        """Count only effects actually dispatched to the native player."""
        return [
            method
            for method, _ in self.kodi.calls
            if method in {"Player.Open", "Player.SetRepeat", "Player.Stop"}
        ]

    def observe_after(self, controller, evidence) -> None:
        """Ask the public observer to exercise a coherent post-cancellation read."""
        previous = evidence["observations"]
        controller.request_observation()
        self.wait_for(lambda: evidence["observations"] > previous)

    def test_one_started_callback_survives_one_failed_read_without_another_event(
        self,
    ) -> None:
        controller, evidence = self.begin()
        self.wait_for(lambda: bool(controller._active.get("autoplay_armed")))
        self.assertTrue(evidence["observed"].wait(2))
        self.assertEqual(evidence["callback_count"], 1)
        self.assertEqual(
            controller._active["attempt_id"], evidence["identity"]["attempt_id"]
        )
        self.assertFalse(controller._active["native_start_pending"])
        proof = controller.status()
        self.assertEqual(proof["state"], "playing")
        self.assertTrue(
            proof["owned"] and proof["file_matches"] and proof["progressing"]
        )
        self.assertEqual(self.mutations(), ["Player.Open", "Player.SetRepeat"])

    def test_native_stop_during_failed_read_never_arms_or_reopens(self) -> None:
        def stopped(controller, identity) -> None:
            self.kodi.file, self.kodi.speed = None, 0
            controller.native_event(runtime.event(identity, "stopped"))

        controller, evidence = self.begin(stopped)
        self.assertTrue(evidence["observed"].wait(2))
        self.assertIsNone(self.kodi.file)
        self.assertFalse((controller._active or {}).get("autoplay_armed", False))
        self.assertEqual(self.mutations(), ["Player.Open", "Player.SetRepeat"])

    def test_foreign_file_after_failed_read_never_receives_old_effects(self) -> None:
        foreign = "/__newer_human_video__.mp4"

        def replaced(_controller, _identity) -> None:
            self.kodi.file, self.kodi.speed, self.kodi.repeat = foreign, 1, "all"

        controller, evidence = self.begin(replaced)
        self.assertTrue(evidence["observed"].wait(2))
        self.assertFalse(controller.status()["owned"])
        self.assertFalse((controller._active or {}).get("autoplay_armed", False))
        self.assertEqual((self.kodi.file, self.kodi.repeat), (foreign, "all"))
        self.assertEqual(self.mutations(), ["Player.Open", "Player.SetRepeat"])

    def test_new_explicit_intent_cannot_inherit_the_older_started_event(self) -> None:
        controller, evidence = self.begin()
        old = evidence["identity"]
        result = controller.next("new-human-intent")
        self.assertEqual(result["state"], "playing")
        newer = dict(controller._active)
        self.assertNotEqual(newer["attempt_id"], old["attempt_id"])
        before = list(self.mutations())
        controller.native_event(runtime.event(old, "started"))
        self.observe_after(controller, evidence)
        self.assertEqual(controller._active["attempt_id"], newer["attempt_id"])
        self.assertFalse(controller._active.get("autoplay_armed", False))
        self.assertEqual(controller.status()["request_id"], "new-human-intent")
        self.assertEqual(self.mutations(), before)
        self.assertEqual(before.count("Player.Open"), 2)

    def test_power_fence_during_failed_read_revokes_deferred_arming(self) -> None:
        def power(controller, _identity) -> None:
            controller.fence_for_power()

        controller, evidence = self.begin(power)
        self.assertTrue(evidence["handled"].is_set())
        self.assertTrue(controller._power_fenced)
        self.assertFalse((controller._active or {}).get("autoplay_armed", False))
        self.assertEqual(self.mutations(), ["Player.Open", "Player.SetRepeat"])

    def test_restart_cannot_treat_an_old_deferred_event_as_a_new_native_start(
        self,
    ) -> None:
        controller, _evidence = self.begin()
        controller.close()
        current_file = self.kodi.file
        mutations = list(self.mutations())
        restored = self.multi(auto_monitor=True)
        # A restart clears the old callback permission before a public read;
        # it need not poll a retired generation or receive another callback.
        restored.observe()
        self.assertFalse((restored._active or {}).get("autoplay_armed", False))
        self.assertFalse((restored._active or {}).get("native_start_pending", False))
        self.assertEqual(self.kodi.file, current_file)
        self.assertEqual(self.mutations(), mutations)

    def persistent_outage(self) -> tuple[threading.Event, Any]:
        """Keep the RPC boundary unavailable after the single real start fault."""
        unavailable = threading.Event()
        unavailable.set()
        native = self.kodi.rpc

        def failing_read(method, params, deadline) -> Any:
            if method == "Player.GetProperties" and unavailable.is_set():
                message = "fixture persistent native properties read outage"
                raise ValueError(message)
            return native(method, params, deadline)

        def retain_outage(controller, _identity) -> None:
            controller._rpc.side_effect = failing_read

        return unavailable, retain_outage

    def test_persistent_read_outage_stops_polling_at_the_bounded_window(self) -> None:
        events = fixtures.fireplace._rotation._events
        _unavailable, fault = self.persistent_outage()
        with (
            patch.object(events, "PENDING_OBSERVATION_WINDOW", 0.12),
            patch.object(events, "PENDING_OBSERVATION_INTERVAL", 0.02),
        ):
            controller, evidence = self.begin(fault)
            self.assertTrue(evidence["observed"].wait(2))
            threading.Event().wait(0.22)
            settled = evidence["observations"]
            native_calls = len(self.kodi.calls)
            threading.Event().wait(0.10)
            self.assertEqual(evidence["observations"], settled)
            self.assertEqual(len(self.kodi.calls), native_calls)
            self.assertFalse((controller._active or {}).get("autoplay_armed", False))
            self.assertEqual(self.mutations(), ["Player.Open", "Player.SetRepeat"])

    def test_explicit_stop_revokes_pending_arming_and_stops_reconciliation(
        self,
    ) -> None:
        events = fixtures.fireplace._rotation._events
        unavailable, fault = self.persistent_outage()
        with (
            patch.object(events, "PENDING_OBSERVATION_WINDOW", 0.40),
            patch.object(events, "PENDING_OBSERVATION_INTERVAL", 0.02),
        ):
            controller, evidence = self.begin(fault)
            self.assertTrue(evidence["observed"].wait(2))
            unavailable.clear()
            stopped = controller.stop()
            self.assertFalse(stopped["owned"])
            self.assertIsNone(self.kodi.file)
            controller.native_event(runtime.event(evidence["identity"], "started"))
            threading.Event().wait(0.10)
            settled = evidence["observations"]
            threading.Event().wait(0.08)
            self.assertEqual(evidence["observations"], settled)
            self.assertFalse((controller._active or {}).get("autoplay_armed", False))
            self.assertEqual(
                self.mutations(), ["Player.Open", "Player.SetRepeat", "Player.Stop"]
            )

    def uncertain_native_start(self) -> tuple[Any, dict[str, Any]]:
        """Emit real AVStart inside Open, then fail only native repeat confirmation."""
        controller = self.multi(auto_monitor=True, operation_timeout=0.4)
        native = controller._rpc
        evidence = {
            "events": 0,
            "failed_reads": 0,
            "identity": None,
            "fault_reached": threading.Event(),
        }

        def native_boundary(method, params, deadline) -> Any:
            if (
                method == "Player.GetProperties"
                and controller._owner._starting
                and controller._owner._startup_phase == "repeat_proof"
            ):
                evidence["failed_reads"] += 1
                evidence["fault_reached"].set()
                message = (
                    "fixture repeat confirmation unavailable until native deadline"
                )
                raise ValueError(message)
            result = native(method, params, deadline)
            if method == "Player.Open":
                identity = dict(controller._pending)
                evidence["identity"] = identity
                evidence["events"] += 1
                self.assertTrue(
                    controller.native_event(runtime.event(identity, "started"))[
                        "accepted"
                    ]
                )
            return result

        wrapper = patch.object(controller, "_rpc", side_effect=native_boundary)
        wrapper.start()
        self.addCleanup(wrapper.stop)
        return controller, evidence

    def test_started_inside_open_survives_unconfirmed_launch_and_promotion(
        self,
    ) -> None:
        controller, evidence = self.uncertain_native_start()
        with self.assertRaisesRegex(controller.Error, "open_unconfirmed"):
            controller.start("started-inside-uncertain-open")
        self.assertGreater(evidence["failed_reads"], 0)
        self.wait_for(lambda: bool((controller._active or {}).get("autoplay_armed")))
        proof = controller.status()
        self.assertEqual(proof["state"], "playing")
        self.assertTrue(
            proof["owned"] and proof["file_matches"] and proof["progressing"]
        )
        generation = json.loads(controller._generation.read_text())
        self.assertEqual(generation["request_id"], evidence["identity"]["attempt_id"])
        self.assertFalse(generation.get("cancelled", False))
        self.assertEqual(evidence["events"], 1)
        self.assertEqual(self.mutations(), ["Player.Open", "Player.SetRepeat"])

    def test_started_callback_and_several_worker_outages_reconcile_without_wake(
        self,
    ) -> None:
        events = fixtures.fireplace._rotation._events
        native = self.kodi.rpc
        evidence = {"remaining": 3, "failed_reads": 0}

        def several_read_failures(method, params, deadline) -> Any:
            if method == "Player.GetProperties" and evidence["remaining"]:
                evidence["remaining"] -= 1
                evidence["failed_reads"] += 1
                message = "fixture consecutive native observation outages"
                raise ValueError(message)
            return native(method, params, deadline)

        def retain_outage(controller, _identity) -> None:
            controller._rpc.side_effect = several_read_failures

        with (
            patch.object(events, "PENDING_OBSERVATION_WINDOW", 0.8),
            patch.object(events, "PENDING_OBSERVATION_INTERVAL", 0.02),
        ):
            controller, callback = self.begin(retain_outage)
            # No request_observation or second native callback: the real worker
            # must retain its bounded read schedule after successive failures.
            self.wait_for(
                lambda: bool((controller._active or {}).get("autoplay_armed"))
            )
            self.assertEqual(evidence["failed_reads"], 3)
            self.assertEqual(evidence["remaining"], 0)
            self.assertEqual(callback["callback_count"], 1)
            self.wait_for(lambda: callback["observations"] >= 4)
            self.assertFalse(controller._active["native_start_pending"])
            self.assertEqual(self.mutations(), ["Player.Open", "Player.SetRepeat"])

    def cancel_uncertain_start(self, *, power: bool) -> tuple[Any, dict[str, Any]]:
        """Cancel publicly while the real launch thread awaits repeat confirmation."""
        controller, evidence = self.uncertain_native_start()
        completed = threading.Event()
        failures = []

        def start() -> None:
            try:
                controller.start("cancel-uncertain-native-start")
            except controller.Error as error:
                failures.append(str(error))
            finally:
                completed.set()

        worker = threading.Thread(target=start, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.assertTrue(evidence["fault_reached"].wait(2))
        if power:
            controller.fence_for_power()
        else:
            controller.stop()
        self.assertTrue(completed.wait(2), "cancelled native launch did not settle")
        self.assertTrue(failures, "cancelled launch unexpectedly reported success")
        controller.observe()
        self.assertFalse((controller._active or {}).get("autoplay_armed", False))
        self.assertFalse((controller._pending or {}).get("autoplay_armed", False))
        self.assertEqual(evidence["events"], 1)
        return controller, evidence

    def test_public_stop_during_unconfirmed_open_cannot_rearm_early_callback(
        self,
    ) -> None:
        self.cancel_uncertain_start(power=False)
        self.assertIsNone(self.kodi.file)
        self.assertEqual(
            self.mutations(), ["Player.Open", "Player.SetRepeat", "Player.Stop"]
        )

    def test_power_fence_during_unconfirmed_open_cannot_rearm_early_callback(
        self,
    ) -> None:
        self.cancel_uncertain_start(power=True)
        self.assertEqual(self.mutations(), ["Player.Open", "Player.SetRepeat"])
