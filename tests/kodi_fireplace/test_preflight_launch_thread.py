"""Manual preflight must stay local while automatic EOF prepares its next file."""

from __future__ import annotations

import threading
import time
from typing import Any
from unittest.mock import patch

import test_rotation as fixtures
from test_runtime_review import event


class PreflightLaunchThreadTests(fixtures.FixtureBase):
    """Keep actual native callbacks, controller locks and worker execution connected."""

    multi = fixtures.RotationCases.multi

    def test_voice_preflight_returns_while_automatic_resolver_holds_launch_lock(
        self,
    ) -> None:
        entered, release, replied = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        hold = False
        responses, failures = [], []

        def resolve(source, _deadline) -> dict[str, Any]:
            if hold:
                entered.set()
                if not release.wait(3):
                    raise TimeoutError
            return {"file": source["path"]}

        controller = self.multi(
            auto_monitor=True, operation_timeout=8, resolver=resolve
        )
        controller.start("initial")
        controller.native_event(event(controller._active, "started"))
        deadline = time.monotonic() + 2
        while (
            not controller._active.get("autoplay_armed") and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        self.assertTrue(controller._active["autoplay_armed"])
        hold = True
        ended = event(controller._active, "ended")
        self.kodi.file, self.kodi.speed = None, 0
        controller.native_event(ended)

        def manual_preflight() -> None:
            try:
                responses.append(controller.preflight("manual-voice"))
            except (fixtures.fireplace.FireplaceError, OSError, ValueError) as error:
                failures.append(type(error).__name__)
            finally:
                replied.set()

        requester = threading.Thread(target=manual_preflight)
        try:
            self.assertTrue(
                entered.wait(2), "native EOF did not start automatic preparation"
            )
            before = list(self.kodi.calls)
            requester.start()
            self.assertTrue(
                replied.wait(0.75), "preflight waited for automatic source resolution"
            )
            self.assertEqual(failures, [])
            self.assertEqual(responses[0]["request_id"], "manual-voice")
            self.assertFalse(responses[0]["available"])
            self.assertEqual(responses[0]["error"], "busy")
            self.assertEqual(responses[0]["eligible_count"], 0)
            self.assertEqual(
                self.kodi.calls, before, "preflight must not dispatch native RPC"
            )
        finally:
            release.set()
            if requester.ident is not None:
                requester.join(4)
        self.assertFalse(requester.is_alive())

    def test_manual_preflight_never_inherits_an_admitted_automatic_cooldown(
        self,
    ) -> None:
        controller = self.multi()
        controller.start("first")
        controller.next("second")
        # All three must have recent history, while the third is the exact active
        # file. Manual selection may return to first; automatic selection may not.
        controller.next("third")
        entered, release = threading.Event(), threading.Event()
        original = controller._cancelled.clear
        automatic = controller._intent_seq, controller._manual_epoch, None
        failures = []

        def pause_admission() -> None:
            original()
            entered.set()
            if not release.wait(3):
                raise TimeoutError

        def admit_automatic() -> None:
            try:
                controller.start("automatic", automatic=automatic, require_owned=True)
            except fixtures.fireplace.FireplaceError as error:
                failures.append(str(error))

        worker = threading.Thread(target=admit_automatic)
        with patch.object(controller._cancelled, "clear", side_effect=pause_admission):
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                before = list(self.kodi.calls)
                proof = controller.preflight("manual-during-admission")
                self.assertTrue(proof["available"])
                self.assertGreater(proof["eligible_count"], 0)
                self.assertEqual(self.kodi.calls, before)
            finally:
                release.set()
                worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, ["no_eligible_source"])
