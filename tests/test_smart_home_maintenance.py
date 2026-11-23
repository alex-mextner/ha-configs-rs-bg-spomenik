# Copyright (c) 2026 Alex Mextner
"""Planned HA restarts hold a scoped marker through actual API readiness."""

import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/host"))
import ha_smart_home_common as common
import ha_smart_home_maintenance as maintenance


class MaintenanceTests(unittest.TestCase):
    """No real Docker command or service request is permitted in this fixture."""

    def setUp(self) -> None:
        docker = patch.object(
            maintenance.shutil, "which", return_value="/fixture/docker"
        )
        docker.start()
        self.addCleanup(docker.stop)
        token = patch.object(maintenance, "ha_token", return_value="fixture-token")
        token.start()
        self.addCleanup(token.stop)

    def test_marker_spans_restart_and_readiness_then_only_owner_removes_it(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "maintenance"

            def run(argv: list, **_kwargs: object) -> subprocess.CompletedProcess:
                self.assertEqual(argv, ["/fixture/docker", "restart", "fixture-ha"])
                self.assertEqual(
                    json.loads(marker.read_text())["owner"], "smart-home-maintenance"
                )
                return subprocess.CompletedProcess(argv, 0)

            def ready(token: str) -> bool:
                self.assertEqual(token, "fixture-token")
                self.assertTrue(marker.exists())
                return True

            with (
                patch.object(maintenance, "HA_MAINTENANCE", marker),
                patch.object(maintenance.subprocess, "run", run),
                patch.object(maintenance, "wait_ready", ready),
            ):
                self.assertEqual(maintenance.restart("fixture-ha"), 0)
            self.assertFalse(marker.exists())

    def test_timeout_and_command_failure_release_owned_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "maintenance"
            for returncode in (0, 3):
                with (
                    patch.object(maintenance, "HA_MAINTENANCE", marker),
                    patch.object(
                        maintenance.subprocess,
                        "run",
                        return_value=subprocess.CompletedProcess([], returncode),
                    ),
                    patch.object(maintenance, "wait_ready", return_value=False) as wait,
                ):
                    self.assertNotEqual(maintenance.restart("fixture-ha"), 0)
                self.assertFalse(marker.exists())
                self.assertEqual(wait.call_count, 1)

    def test_competing_owner_is_never_removed_and_prevents_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "maintenance"
            marker.write_text("another owner")
            with (
                patch.object(maintenance, "HA_MAINTENANCE", marker),
                patch.object(maintenance.subprocess, "run") as run,
                self.assertRaises(FileExistsError),
            ):
                maintenance.restart("fixture-ha")
            run.assert_not_called()
            self.assertEqual(marker.read_text(), "another owner")

    def test_stale_owned_marker_is_reclaimed_but_foreign_host_is_preserved(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "maintenance"
            owner = common.maintenance_owner()
            owner["process_start"] = str(int(owner["process_start"]) + 1)
            marker.write_text(json.dumps(owner))
            marker.chmod(0o600)
            with (
                patch.object(maintenance, "HA_MAINTENANCE", marker),
                patch.object(
                    maintenance.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0),
                ) as run,
                patch.object(maintenance, "wait_ready", return_value=True),
            ):
                self.assertEqual(common.lock_status(marker), "stale")
                self.assertEqual(maintenance.restart("fixture-ha"), 0)
                run.assert_called_once()
                self.assertFalse(marker.exists())
                owner["host_id"] = "0" * 64
                raw = json.dumps(owner)
                marker.write_text(raw)
                with self.assertRaises(FileExistsError):
                    maintenance.restart("fixture-ha")
                self.assertEqual(marker.read_text(), raw)
                self.assertEqual(run.call_count, 1)

    def test_old_boot_reclaim_and_competing_guard_are_serialized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "maintenance"
            owner = common.maintenance_owner()
            owner["boot_id"] = "00000000-0000-0000-0000-000000000000"
            marker.write_text(json.dumps(owner))
            marker.chmod(0o600)
            guard = marker.with_name(marker.name + ".guard")
            with (
                patch.object(maintenance, "HA_MAINTENANCE", marker),
                patch.object(
                    maintenance.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0),
                ) as run,
                patch.object(maintenance, "wait_ready", return_value=True),
                guard.open("w") as locked,
            ):
                guard.chmod(0o600)
                fcntl.flock(locked.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    maintenance.restart("fixture-ha")
                run.assert_not_called()
                fcntl.flock(locked.fileno(), fcntl.LOCK_UN)
                self.assertEqual(maintenance.restart("fixture-ha"), 0)
            self.assertFalse(marker.exists())

    def test_token_failure_happens_before_any_marker_or_docker_operation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "maintenance"
            with (
                patch.object(maintenance, "HA_MAINTENANCE", marker),
                patch.object(
                    maintenance,
                    "ha_token",
                    side_effect=RuntimeError("credential_missing"),
                ),
                patch.object(maintenance.subprocess, "run") as run,
                self.assertRaises(RuntimeError),
            ):
                maintenance.restart("fixture-ha")
            run.assert_not_called()
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_command_timeout_still_holds_marker_through_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "maintenance"

            def ready(_token: str) -> bool:
                self.assertEqual(common.lock_status(marker), "active")
                return True

            with (
                patch.object(maintenance, "HA_MAINTENANCE", marker),
                patch.object(
                    maintenance.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired("docker", 180),
                ) as run,
                patch.object(maintenance, "wait_ready", side_effect=ready) as wait,
            ):
                self.assertEqual(maintenance.restart("fixture-ha"), 1)
                self.assertGreaterEqual(run.call_args.kwargs["timeout"], 120)
                wait.assert_called_once_with("fixture-token")
            self.assertFalse(marker.exists())

    def test_termination_releases_only_own_marker_and_restores_signal_handler(
        self,
    ) -> None:
        before = signal.getsignal(signal.SIGTERM)
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "maintenance"

            def terminate(_token: str) -> bool:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
                return False

            with (
                patch.object(maintenance, "HA_MAINTENANCE", marker),
                patch.object(
                    maintenance.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0),
                ),
                patch.object(maintenance, "wait_ready", side_effect=terminate),
                self.assertRaises(SystemExit) as stopped,
            ):
                maintenance.restart("fixture-ha")
            self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
            self.assertFalse(marker.exists())
            self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_marker_reader_rejects_fifo_and_symlink_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "maintenance"
            os.mkfifo(marker)
            self.assertEqual(common.lock_status(marker), "unknown")
            marker.unlink()
            real = Path(directory) / "foreign"
            real.write_text("foreign")
            marker.symlink_to(real)
            self.assertEqual(common.lock_status(marker), "unknown")
            self.assertEqual(real.read_text(), "foreign")

    def test_exit_preserves_a_replaced_foreign_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "maintenance"

            def replace(_token: str) -> bool:
                marker.unlink()
                marker.write_text("foreign replacement")
                return True

            with (
                patch.object(maintenance, "HA_MAINTENANCE", marker),
                patch.object(
                    maintenance.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0),
                ),
                patch.object(maintenance, "wait_ready", side_effect=replace),
            ):
                self.assertEqual(maintenance.restart("fixture-ha"), 0)
            self.assertEqual(marker.read_text(), "foreign replacement")

    def test_fail_safe_observes_helper_failure_even_when_tee_succeeds(self) -> None:
        script = Path(__file__).resolve().parents[1] / "scripts/ha_fail_safe.sh"
        function = (
            "restart_ha() {"
            + script.read_text()
            .split("restart_ha() {", 1)[1]
            .split("\nstatus_report()", 1)[0]
        )
        fixture = (
            """
LOG=/dev/null
log() { printf '%s\\n' "$*"; }
can_restart_ha() { return 0; }
check_ha() { return 0; }
record_restart_attempt() { return 0; }
python3() { return 7; }
"""
            + function
            + "\nrestart_ha\n"
        )
        result = subprocess.run(  # noqa: S603 - extracted function with every hardware operation replaced by a shell fixture.
            ["/bin/bash", "-c", fixture],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("restart command failed", result.stdout)
        self.assertNotIn("Waiting for HA", result.stdout)

    def test_readiness_requires_running_and_stops_at_bounded_pending_deadline(
        self,
    ) -> None:
        with (
            patch.object(maintenance, "ha_token", return_value="fixture"),
            patch.object(
                maintenance,
                "request_json",
                side_effect=[
                    {"state": "STARTING"},
                    {"state": "RUNNING", "safe_mode": False, "recovery_mode": False},
                ],
            ) as request,
            patch.object(maintenance.time, "sleep") as sleep,
        ):
            self.assertTrue(maintenance.wait_ready("fixture"))
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once()
        with (
            patch.object(maintenance, "ha_token", return_value="fixture"),
            patch.object(maintenance, "request_json", side_effect=OSError),
            patch.object(
                maintenance.time, "monotonic", side_effect=[1000, 1000, 1000, 1121]
            ),
            patch.object(maintenance.time, "sleep"),
        ):
            self.assertFalse(maintenance.wait_ready("fixture"))


if __name__ == "__main__":
    unittest.main()
