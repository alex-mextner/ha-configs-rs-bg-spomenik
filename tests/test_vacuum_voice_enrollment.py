# Copyright (C) 2026 alex-mextner
"""Owner enrollment observes one skill identity without any execution capability."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path


class EnrollmentTests(unittest.TestCase):
    """Accept only modern authorized user IDs and bound their memory lifetime."""

    def setUp(self) -> None:
        path = (
            Path(__file__).resolve().parents[1]
            / "custom_components/vacuum_voice/enrollment.py"
        )
        spec = importlib.util.spec_from_file_location(
            "vacuum_voice_enrollment_test", path
        )
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.clock = 100.0
        self.enrollment = self.module.Enrollment("skill", clock=lambda: self.clock)

    def payload(self, user_id: str = "owner") -> dict:
        return {
            "version": "1.0",
            "session": {"skill_id": "skill", "user": {"user_id": user_id}},
        }

    def test_observe_returns_no_identity_or_execution_result(self) -> None:
        response = self.enrollment.observe(self.payload())
        self.assertNotIn("owner", str(response))
        self.assertEqual(self.enrollment.status()["user_ids"], ["owner"])
        self.assertNotIn("plan", response)

    def test_wrong_skill_is_refused(self) -> None:
        payload = self.payload()
        payload["session"]["skill_id"] = "different"
        with self.assertRaises(self.module.EnrollmentDeniedError):
            self.enrollment.observe(payload)
        self.assertEqual(self.enrollment.status()["user_ids"], [])

    def test_legacy_application_id_cannot_be_enrolled_as_user(self) -> None:
        payload = self.payload()
        payload["session"].pop("user")
        payload["session"]["user_id"] = "legacy-application-id"
        with self.assertRaises(self.module.EnrollmentDeniedError):
            self.enrollment.observe(payload)
        self.assertEqual(self.enrollment.status()["user_ids"], [])

    def test_anonymous_or_malformed_user_is_refused(self) -> None:
        for user in ({}, {"user_id": None}, {"user_id": []}, {"user_id": ""}):
            data = self.payload()
            data["session"]["user"] = user
            with (
                self.subTest(user=user),
                self.assertRaises(self.module.EnrollmentDeniedError),
            ):
                self.enrollment.observe(data)

    def test_observations_are_deduplicated_and_bounded(self) -> None:
        for index in range(10):
            self.enrollment.observe(self.payload(f"person-{index}"))
        self.enrollment.observe(self.payload("person-0"))
        self.assertEqual(len(self.enrollment.status()["user_ids"]), 5)

    def test_expiry_refuses_and_clears_observed_identity(self) -> None:
        self.enrollment.observe(self.payload())
        self.clock += 601
        with self.assertRaises(self.module.EnrollmentDeniedError):
            self.enrollment.observe(self.payload())
        self.assertFalse(self.enrollment.status()["active"])
        self.assertEqual(self.enrollment.status()["user_ids"], [])

    def test_stop_clears_identity_and_refuses_further_requests(self) -> None:
        self.enrollment.observe(self.payload())
        self.enrollment.close()
        self.assertEqual(self.enrollment.status()["user_ids"], [])
        with self.assertRaises(self.module.EnrollmentDeniedError):
            self.enrollment.observe(self.payload())


if __name__ == "__main__":
    unittest.main()
