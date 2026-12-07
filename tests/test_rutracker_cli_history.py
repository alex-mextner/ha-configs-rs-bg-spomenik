"""Focused offline checks for CLI login-history persistence; no tracker traffic."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

SOURCE = Path(__file__).parents[1] / "scripts/rutracker_cli.py"
SPEC = importlib.util.spec_from_file_location(
    "rutracker_cli_history_test_subject", SOURCE
)
cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cli)


def remote_result(**changes: Any) -> Any:
    return {
        "ok": False,
        "status": "requires_user_verification",
        "message": "A fixed safe message.",
        "client": "torrent-finder-cli",
        "version": "0.12.2",
        "http_status": 403,
        "access_stage": "login",
        "challenge_evidence": ["cf_mitigated_challenge", "challenge_interstitial"],
        "password_submitted": True,
        "password_submission_attempted": True,
        "cookie_saved": False,
        "cookie_preserved": True,
        "checked_at": "2026-12-05T19:16:53.430068+00:00",
        "requests": 1,
        **changes,
    }


class LoginHistoryTests(unittest.TestCase):
    """Verify login history behavior."""

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="ha-cli-history-test-")
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.wheel = self.base / "fixture.whl"
        self.wheel.write_bytes(b"offline-wheel-fixture")
        patches = [
            mock.patch.object(cli, "BASE", self.base),
            mock.patch.object(cli, "LOG", self.base / "last-result.json"),
            mock.patch.object(
                cli, "LAST_LOGIN", self.base / "last-login.json", create=True
            ),
            mock.patch.object(cli, "WHEEL", self.wheel),
            mock.patch.object(
                cli, "WHEEL_SHA256", hashlib.sha256(self.wheel.read_bytes()).hexdigest()
            ),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        actual_mkstemp = tempfile.mkstemp

        def private_temp(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("dir") == "/tmp":  # noqa: S108  # Redirect the production temporary-directory request to this private fixture.
                kwargs["dir"] = self.base
            return actual_mkstemp(*args, **kwargs)

        patch = mock.patch.object(cli.tempfile, "mkstemp", side_effect=private_temp)
        patch.start()
        self.addCleanup(patch.stop)

    def invoke(self, action, result) -> Any:
        stdout, stderr = io.StringIO(), io.StringIO()
        completed = subprocess.CompletedProcess([], 0, json.dumps(result), "")
        with (
            mock.patch.object(sys, "argv", ["ha-rutracker", action]),
            mock.patch.object(cli.subprocess, "run", return_value=completed) as run,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main()
        self.assertEqual(run.call_count, 1)
        payload = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(payload["action"], action)
        self.assertIn("Private execution log:", stderr.getvalue())
        return code, json.loads(stdout.getvalue())

    def test_offline_status_preserves_last_real_login(self) -> None:
        _, login = self.invoke("login", remote_result())
        _, status = self.invoke(
            "status",
            remote_result(
                ok=True,
                status="ready",
                checked_at=None,
                http_status=None,
                requests=0,
                access_stage="local",
                challenge_evidence=[],
                password_submitted=False,
                password_submission_attempted=False,
            ),
        )
        self.assertEqual(status["status"], "ready")
        self.assertIsNotNone(
            status.get("last_login"),
            "Offline status discarded the last real login result",
        )
        self.assertEqual(status["status_scope"], "local_readiness")
        self.assertEqual(status["last_login"]["status"], "requires_user_verification")
        self.assertEqual(
            status["last_login"]["checked_at"], remote_result()["checked_at"]
        )
        self.assertEqual(status["last_login"], login["last_login"])
        self.assertEqual(
            json.loads(cli.LOG.read_text())["last_login"], status["last_login"]
        )

    def test_self_test_and_local_failure_never_replace_remote_history(self) -> None:
        cli.save_last_login(remote_result())
        original = cli.LAST_LOGIN.read_bytes()
        _, checked = self.invoke(
            "self-test", remote_result(ok=True, status="self_test_passed", requests=0)
        )
        self.assertEqual(checked["status_scope"], "local_self_test")
        _, failed = self.invoke(
            "login",
            {
                "ok": False,
                "status": "missing_credentials",
                "requests": 0,
            },
        )
        self.assertEqual(failed["status"], "missing_credentials")
        self.assertEqual(failed["last_login"]["status"], "requires_user_verification")
        self.assertEqual(cli.LAST_LOGIN.read_bytes(), original)

    def test_seed_preserves_original_time_source_and_private_mode(self) -> None:
        cli.save_last_login(remote_result())
        record, state = cli.load_last_login()
        self.assertEqual(state, "recorded")
        self.assertEqual(record["checked_at"], "2026-12-05T19:16:53.430068+00:00")
        self.assertEqual(record["source"], "torrent-finder-cli")
        self.assertIs(record["cookie_written"], False)  # noqa: FBT003  # Check boolean identity so truthy non-booleans cannot satisfy this assertion.
        self.assertEqual(cli.LAST_LOGIN.stat().st_mode & 0o777, 0o600)

    def test_newest_actual_instant_wins_across_timezone_offsets(self) -> None:
        cli.save_last_login(remote_result(checked_at="2026-12-05T20:16:53+01:00"))
        cli.save_last_login(
            remote_result(
                checked_at="2026-12-05T19:17:53+00:00", status="access_denied"
            )
        )
        cli.save_last_login(
            remote_result(checked_at="2026-12-05T21:15:53+02:00", status="unverified")
        )
        record, state = cli.load_last_login()
        self.assertEqual(state, "recorded")
        self.assertEqual(record["checked_at"], "2026-12-05T19:17:53+00:00")
        self.assertEqual(record["status"], "access_denied")

    def test_no_secret_values_or_free_messages_enter_history(self) -> None:
        result = remote_result(
            message="private-canary",
            password="private-canary",  # noqa: S106  # Synthetic credential redaction canary.
            cookie="private-canary",
        )
        record = cli.normalize_last_login(result)
        self.assertNotIn("private-canary", json.dumps(record))
        cli.save_last_login(result)
        self.assertNotIn("private-canary", cli.LAST_LOGIN.read_text())
        for key, invalid in [
            ("status", "private-canary"),
            ("status", []),
            ("access_stage", {"private-canary": True}),
            ("challenge_evidence", ["private-canary"]),
            ("authenticated_evidence", ["private-canary"]),
            ("password_submitted", "private-canary"),
            ("cookie_saved", "private-canary"),
        ]:
            with self.subTest(key=key, invalid=invalid):
                self.assertIsNone(
                    cli.normalize_last_login(remote_result(**{key: invalid}))
                )

    def test_invalid_remote_metadata_never_replaces_history(self) -> None:
        cli.save_last_login(remote_result())
        original = cli.LAST_LOGIN.read_bytes()
        for changes in [
            {"checked_at": None},
            {"checked_at": "2026-12-07T12:00:00"},
            {"requests": 0},
            {"requests": True},
            {"requests": 3},
            {"http_status": True},
            {"http_status": 999},
            {"status": "authenticated"},
            {"version": "other"},
        ]:
            with self.subTest(changes=changes):
                result = cli.attach_login_history("login", remote_result(**changes))
                self.assertEqual(result["last_login_state"], "recorded")
                self.assertEqual(cli.LAST_LOGIN.read_bytes(), original)

    def test_corrupt_or_oversized_history_is_not_overwritten(self) -> None:
        for content in [b"{broken", b"x" * (cli.HISTORY_LIMIT + 1)]:
            cli.LAST_LOGIN.write_bytes(content)
            cli.LAST_LOGIN.chmod(0o600)
            self.assertEqual(cli.load_last_login(), (None, "invalid"))
            with self.assertRaises(OSError):
                cli.save_last_login(remote_result())
            self.assertEqual(cli.LAST_LOGIN.read_bytes(), content)

    def test_symlink_history_and_nonregular_lock_are_rejected(self) -> None:
        target = self.base / "owned-target"
        target.write_text("untouched")
        cli.LAST_LOGIN.symlink_to(target)
        self.assertEqual(cli.load_last_login(), (None, "unreadable"))
        with self.assertRaises(OSError):
            cli.save_last_login(remote_result())
        self.assertEqual(target.read_text(), "untouched")
        cli.LAST_LOGIN.unlink()
        lock = self.base / "last-login.lock"
        lock.unlink(missing_ok=True)
        os.mkfifo(lock, 0o600)
        with self.assertRaises(OSError):
            cli.save_last_login(remote_result())

    def test_busy_writer_does_not_block_or_overwrite(self) -> None:
        cli.save_last_login(remote_result())
        original = cli.LAST_LOGIN.read_bytes()
        with (self.base / "last-login.lock").open("r+") as lock:
            cli.fcntl.flock(lock, cli.fcntl.LOCK_EX | cli.fcntl.LOCK_NB)
            result = cli.attach_login_history(
                "login", remote_result(checked_at="2026-12-06T00:00:00+00:00")
            )
        self.assertEqual(result["last_login_state"], "save_failed")
        self.assertEqual(cli.LAST_LOGIN.read_bytes(), original)

    def test_history_save_failure_is_separate_from_remote_outcome(self) -> None:
        cli.save_last_login(remote_result())
        with mock.patch.object(
            cli, "save_last_login", side_effect=OSError("private-canary")
        ):
            code, result = self.invoke("login", remote_result(status="access_denied"))
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "access_denied")
        self.assertEqual(result["last_login_state"], "save_failed")
        self.assertEqual(result["last_login"]["status"], "requires_user_verification")
        self.assertNotIn("private-canary", json.dumps(result))

    def test_history_rejects_unknown_fields_and_unsafe_permissions(self) -> None:
        cli.save_last_login(remote_result())
        original = json.loads(cli.LAST_LOGIN.read_text())
        cli.LAST_LOGIN.write_text(json.dumps({**original, "cookie": "private-canary"}))
        self.assertEqual(cli.load_last_login(), (None, "invalid"))
        cli.LAST_LOGIN.write_text(json.dumps(original))
        cli.LAST_LOGIN.chmod(0o644)
        self.assertEqual(cli.load_last_login(), (None, "invalid"))


if __name__ == "__main__":
    unittest.main()
