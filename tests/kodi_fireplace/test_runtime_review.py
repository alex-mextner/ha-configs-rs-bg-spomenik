"""Exercise reviewed lifecycle boundaries through the actual controller worker."""

from __future__ import annotations

import json
import threading
import time
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import test_rotation as fixtures
import test_source_admission as admission
from test_manifest_http import load

endpoints = load("ha_host_fireplace")


def event(identity, kind) -> dict[str, Any]:
    """Use the native callback schema and exact persisted playback identity."""
    return {
        "event": kind,
        "event_id": uuid4().hex,
        "attempt_id": identity["attempt_id"],
        "file_hash": identity["file_hash"],
        "occurred_at": time.time(),
        "duration_seconds": identity["duration_seconds"],
    }


class RuntimeReviewTests(fixtures.FixtureBase):
    """Keep real ownership, admission, event queue, and observer threads connected."""

    multi = fixtures.RotationCases.multi
    make = admission.AdmissionTests.make

    def wait_for(self, predicate, timeout=3) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("controller worker did not settle the expected state")

    def endpoint(self, controller, **options: Any) -> Any:
        value = endpoints.FireplaceEndpoints(
            lambda *_a, **_k: None, self.root, ValueError, **options
        )
        value._controller = controller
        return value

    def test_owned_next_can_fall_back_after_replacement_never_progresses(self) -> None:
        controller = self.multi(operation_timeout=8)
        controller.start("initial")
        native = controller._rpc

        def stall_second(method, params, deadline) -> Any:
            value = native(method, params, deadline)
            if method == "Player.GetProperties" and self.kodi.file == str(
                self.root / "1.webm"
            ):
                value["time"] = {"seconds": 0}
            return value

        controller._rpc = stall_second
        proof = controller.next("replace-with-fallback")
        self.assertEqual(proof["source_id"], "local-2")
        self.assertTrue(proof["progressing"])
        opened = [
            args["item"]["file"]
            for name, args in self.kodi.calls
            if name == "Player.Open"
        ]
        self.assertEqual(
            opened, [str(self.root / (str(i) + ".webm")) for i in range(3)]
        )

    def test_restart_observes_pending_until_native_progress_without_status_poll(
        self,
    ) -> None:
        original = self.multi()
        original.start("survives-restart")
        original.close()
        selection = self.root / "fireplace-selection.json"
        state = json.loads(selection.read_text())
        state["pending"] = {**state["active"], "phase": "opening"}
        state["active"] = None
        selection.write_text(json.dumps(state))
        before = list(self.kodi.calls)
        restored = self.multi(auto_monitor=True)
        restored.native_event(event(restored._pending, "started"))
        self.wait_for(lambda: restored.status()["state"] == "playing")
        self.assertTrue(restored._active["autoplay_armed"])
        self.assertIsNone(json.loads(selection.read_text())["pending"])
        self.assertEqual(restored.status()["request_id"], "survives-restart")
        self.assertFalse(
            [
                name
                for name, _ in self.kodi.calls[len(before) :]
                if name in {"Player.Open", "Player.Stop", "Player.SetRepeat"}
            ]
        )

    def test_started_inside_open_arms_real_worker_and_eof_opens_next(self) -> None:
        controller = self.multi(auto_monitor=True)
        native = controller._rpc

        def notify_started(method, params, deadline) -> Any:
            value = native(method, params, deadline)
            if method == "Player.Open":
                controller.native_event(event(controller._pending, "started"))
            return value

        controller._rpc = notify_started
        controller.start("callback-during-launch")
        self.wait_for(lambda: controller._active.get("autoplay_armed"))
        old = dict(controller._active)
        self.kodi.file, self.kodi.speed = None, 0
        controller.native_event(event(old, "ended"))
        self.wait_for(
            lambda: (
                controller.status().get("source_id") == "local-1"
                and controller.status()["state"] == "playing"
            )
        )
        self.assertEqual(sum(name == "Player.Open" for name, _ in self.kodi.calls), 2)

    def test_one_failed_event_does_not_strand_following_stop_callback(self) -> None:
        controller = self.multi(auto_monitor=True)
        controller.start("events")
        original = controller._store
        failed = False

        def fail_once() -> None:
            nonlocal failed
            if not failed:
                failed = True
                message = "fixture-storage-failure"
                raise OSError(message)
            original()

        with patch.object(controller, "_store", side_effect=fail_once):
            with controller._lock:
                controller.native_event(event(controller._active, "started"))
                controller.native_event(event(controller._active, "stopped"))
            self.wait_for(lambda: controller._active.get("manual_intervened"))
        self.assertTrue(failed)
        self.assertFalse(controller._active["autoplay_armed"])
        self.assertTrue(controller._events.empty())

    def test_http_status_reads_published_receipt_without_native_rpc(self) -> None:
        controller = self.multi()
        controller.start("status")
        before = list(self.kodi.calls)
        proof = self.endpoint(controller).status()
        self.assertEqual(proof["request_id"], "status")
        self.assertEqual(self.kodi.calls, before)

    def test_power_fence_does_not_wait_for_resolver_or_issue_native_commands(
        self,
    ) -> None:
        entered, release, fenced = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        failures = []

        def resolve(source, _deadline) -> dict[str, Any]:
            entered.set()
            if not release.wait(3):
                raise TimeoutError
            return {"file": source["path"]}

        controller = self.multi(resolver=resolve)

        def launch() -> None:
            try:
                controller.start("power-race")
            except fixtures.fireplace.FireplaceError as error:
                failures.append(str(error))

        def power() -> None:
            self.endpoint(controller).cancel_for_power()
            fenced.set()

        starter = threading.Thread(target=launch)
        stopper = threading.Thread(target=power)
        starter.start()
        try:
            self.assertTrue(entered.wait(1))
            before = list(self.kodi.calls)
            stopper.start()
            self.assertTrue(fenced.wait(0.3), "power-off waited for source preparation")
            self.assertEqual(self.kodi.calls, before)
        finally:
            release.set()
            starter.join(4)
            if stopper.ident is not None:
                stopper.join(4)
        self.assertTrue(failures)
        self.assertFalse(any(name == "Player.Open" for name, _ in self.kodi.calls))

    def test_power_fence_storage_and_audit_failure_do_not_abort_native_power_off(
        self,
    ) -> None:
        controller = self.multi()
        controller.start("power-storage")
        endpoint = self.endpoint(
            controller,
            audit=lambda *_a, **_k: (_ for _ in ()).throw(OSError("audit-secret")),
        )
        before = list(self.kodi.calls)
        with patch.object(
            controller, "_write_state", side_effect=OSError("storage-secret")
        ):
            endpoint.cancel_for_power()
        self.assertTrue(controller._cancelled.is_set())
        self.assertTrue(controller._stop_requested)
        self.assertEqual(self.kodi.calls, before)

    def test_rejected_before_open_does_not_consume_recording_history(self) -> None:
        sources = [
            admission.approved_source(self.root, name) for name in ("first", "second")
        ]
        controller = self.make(sources)
        controller.start("first")
        original = controller._policy.writer
        before = dict(controller._policy.history)

        def replace_during_write(path, value) -> None:
            original(path, value)
            self.kodi.file = "/human/newer-video.mkv"

        controller._policy.writer = replace_during_write
        with self.assertRaises(fixtures.fireplace.FireplaceError):
            controller.next("rejected")
        self.assertEqual(controller._policy.history, before)
        self.assertEqual(
            json.loads(controller._policy.path.read_text())["history"], before
        )
        self.assertEqual(self.kodi.file, "/human/newer-video.mkv")

    def test_exact_not_dispatched_error_releases_only_its_history_reservation(
        self,
    ) -> None:
        controller = self.multi()
        controller.start("first")
        native = controller._rpc
        before = dict(controller._policy.history)

        def refuse_open(method, params, deadline) -> Any:
            if method == "Player.Open":
                message = "newer_media_intent"
                raise fixtures.fireplace.RpcNotDispatchedError(message)
            return native(method, params, deadline)

        controller._rpc = refuse_open
        with self.assertRaises(fixtures.fireplace.FireplaceError):
            controller.next("refused")
        self.assertEqual(controller._policy.history, before)

    def test_numeric_content_identity_is_not_approved(self) -> None:
        source = admission.approved_source(self.root)
        source["content_id"] = 42
        controller = self.make([source])
        self.assertFalse(controller.preflight("invalid-identity")["available"])
        self.assertEqual(self.kodi.calls, [])

    def test_favorite_affects_seen_recordings_but_unseen_recording_remains_first(
        self,
    ) -> None:
        now = [10000.0]
        sources = [
            admission.approved_source(self.root, name) for name in ("a", "b", "c")
        ]
        controller = self.make(sources, wall_clock=lambda: now[0])
        self.assertEqual(controller.start("a")["source_id"], "a")
        now[0] += 1
        self.assertEqual(controller.next("b")["source_id"], "b")
        controller.preference("b", "favorite")
        now[0] += 1
        self.assertEqual(controller.next("unseen")["source_id"], "c")
        now[0] += 1
        self.assertEqual(controller.next("seen-favorite")["source_id"], "b")
