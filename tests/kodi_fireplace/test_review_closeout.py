# Copyright (c) 2026 alex-mextner
"""Reproduce reviewed lifecycle failures through real owners and native callbacks."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Any
from unittest.mock import patch

import test_rotation as fixtures
import test_source_admission as admission
import test_stall_recovery as stalls
from test_manifest_http import bridge
from test_runtime_review import event

endpoints = bridge._fireplace_http


class AdmissionLock:
    """Observe a power thread reaching the real admission lock, without sleep races."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.power_waiting = threading.Event()

    def __enter__(self) -> None:
        """Signal the observed thread before acquiring the actual lock."""
        if threading.current_thread().name == "fixture-power":
            self.power_waiting.set()
        self.lock.acquire()

    def __exit__(self, *_args: object) -> None:
        """Release the actual lock after the observed critical section."""
        self.lock.release()


class ReviewCloseoutTests(fixtures.FixtureBase):
    """Keep selection, repeat ownership, public requests and event processing joined."""

    multi = fixtures.RotationCases.multi
    make = admission.AdmissionTests.make
    begin = stalls.SilentStallTests.begin
    event = stalls.SilentStallTests.event
    deliver = stalls.SilentStallTests.deliver
    advance = stalls.SilentStallTests.advance
    opens = stalls.SilentStallTests.opens

    def setUp(self) -> None:
        super().setUp()
        self.kodi = stalls.ClockKodi()
        self.timers = stalls.Timers()
        timer = patch.object(
            fixtures.fireplace._rotation.threading, "Timer", self.timers.timer
        )
        timer.start()
        self.addCleanup(timer.stop)

    def endpoint(self, controller) -> Any:
        endpoint = endpoints.FireplaceEndpoints(
            lambda *_a, **_k: None, self.root, ValueError
        )
        endpoint._controller = controller
        return endpoint

    def test_one_failed_watchdog_read_preserves_eof_permission_and_retries(
        self,
    ) -> None:
        controller = self.begin()
        native = controller._rpc
        failed = False

        def outage(method, params, deadline) -> Any:
            nonlocal failed
            if method == "Player.GetProperties" and not failed:
                failed = True
                message = "fixture diagnostic read outage"
                raise OSError(message)
            return native(method, params, deadline)

        controller._rpc = outage
        self.advance(controller)
        self.assertTrue(failed)
        self.assertTrue(controller._active["autoplay_armed"])
        self.assertEqual(controller.status()["state"], "playing")
        self.assertIsNone(controller.status()["error"])
        before = len(self.kodi.calls)
        self.advance(controller)
        self.assertGreater(len(self.kodi.calls), before)
        identity = dict(controller._active)
        self.kodi.file, self.kodi.speed = None, 0
        controller.native_event(event(identity, "ended"))
        controller._drain_events()
        self.assertEqual(self.opens(), 2)
        self.assertEqual(controller.status()["source_id"], "local-1")

    def test_resume_read_outage_does_not_latch_paused_for_the_remaining_recording(
        self,
    ) -> None:
        controller = self.begin()
        self.kodi.speed = 0
        self.deliver(controller, "paused")
        native = controller._rpc
        failed = False

        def outage(method, params, deadline) -> Any:
            nonlocal failed
            if method == "Player.GetProperties" and not failed:
                failed = True
                message = "fixture resume observation outage"
                raise OSError(message)
            return native(method, params, deadline)

        self.kodi.speed = 1
        controller._rpc = outage
        self.deliver(controller, "resumed")
        self.assertTrue(failed)
        self.assertTrue(controller._active["autoplay_armed"])
        self.assertFalse(controller._active["autoplay_paused"])
        self.advance(controller)
        identity = dict(controller._active)
        self.kodi.file, self.kodi.speed = None, 0
        controller.native_event(event(identity, "ended"))
        controller._drain_events()
        self.assertEqual(self.opens(), 2)

    def test_failed_next_rearms_the_preserved_recording_watchdog(self) -> None:
        controller = self.begin()
        native_resolver = controller._resolver

        def unavailable(_source, _deadline) -> None:
            message = "fixture public source unavailable"
            raise fixtures.fireplace.SourceUnavailable(message)

        controller._resolver = unavailable
        with self.assertRaisesRegex(
            fixtures.fireplace.FireplaceError, "sources_unavailable"
        ):
            controller.next("failed-next")
        self.assertEqual(controller.status()["request_id"], "failed-next")
        self.assertEqual(controller.status()["state"], "error")
        controller._resolver = native_resolver
        self.kodi.freeze()
        self.advance(controller)
        self.advance(controller)
        self.assertEqual(self.opens(), 2)
        self.assertEqual(controller.status()["source_id"], "local-1")

    def test_empty_next_never_publishes_a_fake_starting_transition(self) -> None:
        controller = self.begin()
        original = controller._active
        controller._sources = controller._sources[:1]
        published = []
        publish = controller._publish

        def capture(value) -> Any:
            published.append(value["state"])
            return publish(value)

        with (
            patch.object(controller, "_publish", side_effect=capture),
            self.assertRaisesRegex(
                fixtures.fireplace.FireplaceError, "no_eligible_source"
            ),
        ):
            controller.next("no-other-recording")
        self.assertNotIn("starting", published)
        self.assertIs(controller._active, original)
        self.assertEqual(self.opens(), 1)
        self.assertEqual(controller.status()["request_id"], "no-other-recording")
        self.assertEqual(controller.status()["error"], "no_eligible_source")

    def test_automatic_owned_stop_callback_does_not_cancel_the_next_fallback(
        self,
    ) -> None:
        controller = self.begin(operation_timeout=8)
        native = controller._rpc
        stopped = []

        def stall_and_notify(method, params, deadline) -> Any:
            identity = (
                dict(controller._pending)
                if method == "Player.Stop" and controller._pending
                else None
            )
            value = native(method, params, deadline)
            if method == "Player.GetProperties" and self.kodi.file == str(
                self.root / "1.webm"
            ):
                value["time"] = {"seconds": 0}
            if identity is not None:
                stopped.append(identity["source_id"])
                controller.native_event(event(identity, "stopped"))
            return value

        controller._rpc = stall_and_notify
        identity = dict(controller._active)
        self.kodi.file, self.kodi.speed = None, 0
        controller.native_event(event(identity, "ended"))
        controller._drain_events()
        self.assertEqual(stopped, ["local-1"])
        self.assertEqual(controller.status()["source_id"], "local-2")
        self.assertTrue(controller.status()["progressing"])
        self.assertEqual(self.opens(), 3)

    def test_trailing_online_alias_does_not_shorten_the_last_real_attempt(self) -> None:
        first = admission.approved_source(self.root, "unavailable")
        local = admission.approved_source(
            self.root, "last-local", content_id="same-recording"
        )
        alias = {
            **local,
            "id": "last-online",
            "kind": "youtube",
            "youtube_id": "nHLrPFCkhN4",
        }
        prepared = []

        def resolver(source, _deadline) -> dict[str, Any]:
            prepared.append(source["id"])
            if source["id"] == "unavailable":
                message = "fixture missing first source"
                raise fixtures.fireplace.SourceUnavailable(message)
            return {"file": source["path"]}

        controller = self.multi(
            sources=[first, local, alias], resolver=resolver, operation_timeout=8
        )
        native = controller._rpc

        def buffered(method, params, deadline) -> Any:
            value = native(method, params, deadline)
            if (
                method == "Player.GetProperties"
                and self.kodi.file
                and time.monotonic() - self.kodi.started < 5
            ):
                value["time"] = {"seconds": 0}
            return value

        controller._rpc = buffered
        proof = controller.start("trailing-alias")
        self.assertEqual(proof["source_id"], "last-local")
        self.assertTrue(proof["progressing"])
        self.assertEqual(prepared, ["unavailable", "last-local"])
        self.assertFalse(any(method == "Player.Stop" for method, _ in self.kodi.calls))

    def test_preference_fails_promptly_instead_of_targeting_a_later_recording(
        self,
    ) -> None:
        controller = self.multi()
        controller.start("first")
        ready, done = threading.Event(), threading.Event()
        outcomes = []

        def preference() -> None:
            ready.set()
            try:
                outcomes.append(controller.preference(None, "exclude"))
            except fixtures.fireplace.FireplaceError as error:
                outcomes.append(str(error))
            finally:
                done.set()

        worker = threading.Thread(target=preference)
        with controller._lock:
            worker.start()
            self.assertTrue(ready.wait(1))
            prompt = done.wait(0.3)
            controller.next("changed-before-old-preference-could-run")
        worker.join(3)
        self.assertTrue(prompt, "preference waited for unrelated launch completion")
        self.assertEqual(outcomes, ["busy"])
        self.assertEqual(controller._policy.preferences, {})

    def test_idle_power_fence_keeps_idle_and_performs_no_native_rpc(self) -> None:
        controller = self.multi()
        before = list(self.kodi.calls)
        controller.fence_for_power()
        self.assertEqual(controller.status()["state"], "idle")
        self.assertFalse(controller.status()["owned"])
        self.assertEqual(self.kodi.calls, before)

    def test_power_fence_cannot_be_cleared_by_inflight_start_admission(self) -> None:
        controller = self.multi()
        lock = AdmissionLock()
        controller._cancel_lock = lock
        clear_entered, fenced = threading.Event(), threading.Event()
        failures = []
        clear = controller._cancelled.clear

        def paused_clear() -> None:
            clear_entered.set()
            if not lock.power_waiting.wait(2):
                message = "power did not reach admission boundary"
                raise TimeoutError(message)
            clear()

        def start() -> None:
            try:
                controller.start("racing-start")
            except fixtures.fireplace.FireplaceError as error:
                failures.append(str(error))

        def power() -> None:
            controller.fence_for_power()
            fenced.set()

        starter = threading.Thread(target=start)
        stopper = threading.Thread(target=power, name="fixture-power")
        with patch.object(controller._cancelled, "clear", side_effect=paused_clear):
            with controller._lock:
                starter.start()
                try:
                    self.assertTrue(clear_entered.wait(1))
                    stopper.start()
                    self.assertTrue(fenced.wait(2))
                    remained_fenced = controller._cancelled.is_set()
                finally:
                    lock.power_waiting.set()
            starter.join(4)
            if stopper.ident is not None:
                stopper.join(4)
        self.assertTrue(
            remained_fenced, "start admission erased the completed power fence"
        )
        self.assertTrue(failures)
        self.assertFalse(any(name == "Player.Open" for name, _ in self.kodi.calls))

    def test_confirmed_native_unit_stop_settles_the_active_receipt_without_rpc(
        self,
    ) -> None:
        controller = self.multi()
        controller.start("owned-before-power")
        self.kodi.file, self.kodi.speed = None, 0
        before = list(self.kodi.calls)
        with (
            patch.object(bridge, "_fireplace_endpoints", self.endpoint(controller)),
            patch.object(bridge, "kodi_running", return_value=False),
            patch.object(
                bridge,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "inactive\n", ""),
            ),
        ):
            result = bridge.stop_kodi()
        self.assertEqual(result["kodi"], "not_running")
        self.assertEqual(controller.status()["state"], "idle")
        self.assertFalse(controller.status()["owned"])
        self.assertEqual(self.kodi.calls, before)
        self.assertIsNone(json.loads(controller._state_path.read_text())["active"])

    def test_confirmed_shutdown_settles_after_an_older_resolver_unwinds(self) -> None:
        controller = self.multi()
        controller.start("before-blocked-replacement")
        entered, release = threading.Event(), threading.Event()
        failures = []

        def blocked(source, _deadline) -> dict[str, Any]:
            entered.set()
            if not release.wait(3):
                raise TimeoutError
            return {"file": source["path"]}

        def launch() -> None:
            try:
                controller.next("pending-at-shutdown")
            except fixtures.fireplace.FireplaceError as error:
                failures.append(str(error))

        controller._resolver = blocked
        worker = threading.Thread(target=launch)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.kodi.file, self.kodi.speed = None, 0
            before = list(self.kodi.calls)
            with (
                patch.object(bridge, "_fireplace_endpoints", self.endpoint(controller)),
                patch.object(bridge, "kodi_running", return_value=False),
                patch.object(
                    bridge,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, "inactive\n", ""),
                ),
            ):
                self.assertEqual(bridge.stop_kodi()["kodi"], "not_running")
            self.assertEqual(self.kodi.calls, before)
        finally:
            release.set()
            worker.join(4)
        self.assertTrue(failures)
        self.assertEqual(controller.status()["state"], "idle")
        self.assertFalse(controller.status()["owned"])
        self.assertIsNone(json.loads(controller._state_path.read_text())["pending"])
        self.assertEqual(self.opens(), 1)

    def test_stale_unit_stop_completion_cannot_clear_a_newer_playing_intent(
        self,
    ) -> None:
        controller = self.multi()
        controller.start("old-owner")
        endpoint = self.endpoint(controller)

        def newer_start(*_args: object) -> dict[str, str]:
            controller.start("new-human-intent")
            return {"kodi": "stopped"}

        with (
            patch.object(bridge, "_fireplace_endpoints", endpoint),
            patch.object(bridge._fireplace_http, "stop_kodi", side_effect=newer_start),
        ):
            bridge.stop_kodi()
        self.assertEqual(controller.status()["request_id"], "new-human-intent")
        self.assertEqual(controller.status()["state"], "playing")
        self.assertTrue(controller.status()["owned"])

    def test_previous_repeat_migration_cannot_mask_a_later_native_stop(self) -> None:
        sources = [
            admission.approved_source(self.root, name)
            for name in ("first", "second", "third")
        ]
        legacy = self.make(sources)
        legacy._owner._repeat_mode = "one"
        legacy.start("legacy")
        legacy.close()
        controller = self.make(sources)
        controller.next("migrate-repeat")
        self.assertEqual(controller._owner.replacement_idle_repeat, "off")

        def user_stopped(source, _deadline) -> dict[str, Any]:
            self.kodi.file, self.kodi.speed = None, 0
            return {"file": source["path"]}

        controller._resolver = user_stopped
        with self.assertRaises(fixtures.fireplace.FireplaceError):
            controller.next("stopped-before-dispatch")
        self.assertEqual(self.opens(), 2)
        self.assertIsNone(self.kodi.file)
