# Copyright (C) 2026 alex-mextner
"""Exercise a transient post-repeat native read through the complete controller."""

from __future__ import annotations

import time
from typing import Any

import test_rotation as fixtures


class NativeRepeatProofRetryTests(fixtures.FixtureBase):
    """Keep one owned launch while retrying its complete native observation."""

    def fail_once_after_repeat(self, change_native=lambda: None) -> dict[str, Any]:
        """Fault the actual GetProperties after SetRepeat has returned its ACK."""
        original = self.kodi.rpc
        evidence: dict[str, Any] = {
            "repeat_acknowledged": False,
            "fault_index": None,
            "calls": [],
        }

        def rpc(method, params, deadline) -> Any:
            evidence["calls"].append(method)
            if (
                method == "Player.GetProperties"
                and evidence["repeat_acknowledged"]
                and evidence["fault_index"] is None
            ):
                evidence["fault_index"] = len(evidence["calls"]) - 1
                evidence["remaining_at_failure"] = deadline - time.monotonic()
                change_native()
                message = "fixture transient native properties failure"
                raise ValueError(message)
            result = original(method, params, deadline)
            if method == "Player.SetRepeat":
                evidence["repeat_acknowledged"] = True
            return result

        self.kodi.rpc = rpc
        return evidence

    def mutations(self) -> list[str]:
        """Count only dispatched native playback mutations."""
        return [
            method
            for method, _ in self.kodi.calls
            if method in {"Player.Open", "Player.SetRepeat", "Player.Stop"}
        ]

    def test_one_properties_failure_after_repeat_retries_whole_snapshot(self) -> None:
        evidence = self.fail_once_after_repeat()
        controller = self.controller()
        proof = controller.start("transient-after-repeat")
        self.assertEqual(proof["state"], "playing")
        self.assertTrue(proof["progressing"])
        self.assertTrue(proof["file_matches"])
        self.assertEqual(proof["repeat"], "off")
        self.assertEqual(proof["request_id"], "transient-after-repeat")
        self.assertFalse(controller._cancelled.is_set())
        self.assertEqual(controller._active["request_id"], "transient-after-repeat")
        self.assertIsNone(controller._pending)
        index = evidence["fault_index"]
        self.assertIsNotNone(index)
        self.assertGreater(evidence["remaining_at_failure"], 0)
        self.assertEqual(
            evidence["calls"][index + 1 : index + 4],
            ["Player.GetActivePlayers", "Player.GetItem", "Player.GetProperties"],
        )
        self.assertEqual(self.mutations(), ["Player.Open", "Player.SetRepeat"])

    def replaced_during_retry(self, *, stopped: bool) -> None:
        """Change actual native identity at the failed read, not an internal flag."""
        foreign = None if stopped else "/__newer_user_video__.mp4"

        def human_intent() -> None:
            self.kodi.file = foreign
            self.kodi.speed = 0 if stopped else 1
            self.kodi.repeat = "all"

        evidence = self.fail_once_after_repeat(human_intent)
        controller = self.controller()
        try:
            proof = controller.start("human-change-during-repeat-proof")
        except fixtures.fireplace.FireplaceError:
            proof = controller.status()
        self.assertIsNotNone(evidence["fault_index"])
        self.assertNotEqual(proof["state"], "playing")
        self.assertEqual(self.kodi.file, foreign)
        self.assertEqual(self.kodi.repeat, "all")
        self.assertEqual(self.mutations(), ["Player.Open", "Player.SetRepeat"])
        later = evidence["calls"][evidence["fault_index"] + 1 :]
        self.assertNotIn("Player.Open", later)
        self.assertNotIn("Player.SetRepeat", later)
        self.assertNotIn("Player.Stop", later)

    def test_foreign_file_after_transient_read_never_receives_old_mutation(
        self,
    ) -> None:
        self.replaced_during_retry(stopped=False)

    def test_native_stop_after_transient_read_never_reopens_or_changes_repeat(
        self,
    ) -> None:
        self.replaced_during_retry(stopped=True)
