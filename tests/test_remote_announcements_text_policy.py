# Copyright (c) 2026 Alex Ultra
"""Pure policy checks for queued, quiet-hour-aware room announcements."""

import importlib.util
import unittest
from datetime import time
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / (
    "custom_components/remote_announcements/text_policy.py"
)
SPEC = importlib.util.spec_from_file_location("text_policy", PATH)
policy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(policy)


class TextPolicyTests(unittest.TestCase):
    """A queued incident needs current evidence and an allowed local time."""

    def test_current_problem_is_allowed_during_the_day(self) -> None:
        self.assertTrue(
            policy.may_announce(
                current="on",
                expected="on",
                enabled="on",
                now=time(12),
                window=(time(8), time(22)),
            )
        )

    def test_recovery_or_unknown_cancels_queued_speech(self) -> None:
        for current in ("off", "unknown", "unavailable", None):
            with self.subTest(current=current):
                self.assertFalse(
                    policy.may_announce(
                        current=current,
                        expected="on",
                        enabled="on",
                        now=time(12),
                        window=(time(8), time(22)),
                    )
                )

    def test_connectivity_condition_is_explicit(self) -> None:
        self.assertTrue(
            policy.may_announce(
                current="off",
                expected="off",
                enabled="on",
                now=time(12),
                window=(time(8), time(22)),
            )
        )
        self.assertFalse(
            policy.may_announce(
                current="unknown",
                expected="off",
                enabled="on",
                now=time(12),
                window=(time(8), time(22)),
            )
        )

    def test_quiet_hours_and_disabled_voice_are_silent(self) -> None:
        for now, enabled in (
            (time(7, 59), "on"),
            (time(22), "on"),
            (time(12), "off"),
            (time(12), "unknown"),
        ):
            with self.subTest(now=now, enabled=enabled):
                self.assertFalse(
                    policy.may_announce(
                        current="on",
                        expected="on",
                        enabled=enabled,
                        now=now,
                        window=(time(8), time(22)),
                    )
                )

    def test_window_start_is_inclusive(self) -> None:
        self.assertTrue(policy.in_window(time(8), time(8), time(22)))

    def test_overnight_window_is_supported_without_enabling_all_day(self) -> None:
        self.assertTrue(policy.in_window(time(23), time(22), time(8)))
        self.assertFalse(policy.in_window(time(12), time(22), time(8)))
        self.assertFalse(policy.in_window(time(12), time(8), time(8)))


if __name__ == "__main__":
    unittest.main()
