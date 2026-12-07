"""CLI integration with the shared library and a controlled HTTP transport."""

import contextlib
import io
import json
import os
import secrets
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import transmission_cli

if __package__:
    from .test_transmission_ha_client import HTTPBoundary
else:
    from test_transmission_ha_client import HTTPBoundary


class CLITests(unittest.TestCase):
    """Verify CLI results, HA routing, and credential-safe diagnostics."""

    def run_cli(
        self, arguments, responses, *, password=None
    ) -> tuple[int | str | None, str, str, list[tuple[str, str, Any]]]:
        output, errors = io.StringIO(), io.StringIO()
        boundary = HTTPBoundary(responses)
        with (
            patch.dict(os.environ, {"HA_TOKEN": "fixture-token"}),
            patch("urllib.request.OpenerDirector.open", boundary),
            patch("getpass.getpass", return_value=password or ""),
            patch("sys.stdin.isatty", return_value=True),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            try:
                code = transmission_cli.main(arguments)
            except SystemExit as exc:
                code = exc.code
        for raw_path in {
            line.removeprefix("Log: ")
            for line in errors.getvalue().splitlines()
            if line.startswith("Log: ")
        }:
            log = Path(raw_path)
            if password:
                self.assertNotIn(password, log.read_text())
            log.unlink(missing_ok=True)
        return code, output.getvalue(), errors.getvalue(), boundary.requests

    def test_local_status_has_success_exit_without_claiming_authentication(
        self,
    ) -> None:
        code, output, _, calls = self.run_cli(
            ["status", "--local"],
            [
                {
                    "service_response": {
                        "ok": False,
                        "status": "unverified",
                        "password_saved": True,
                    }
                }
            ],
        )
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output)["password_saved"])
        self.assertEqual(calls[0][2], {"local_only": True})

    def test_save_prompts_without_putting_password_in_arguments_or_logs(self) -> None:
        password = secrets.token_urlsafe(24)
        code, output, errors, calls = self.run_cli(
            ["save-credentials", "--username", "ultra"],
            [
                {
                    "service_response": {
                        "ok": True,
                        "password_save_ok": True,
                        "password_saved": True,
                    }
                }
            ],
            password=password,
        )
        self.assertEqual(code, 0)
        self.assertTrue(calls[0][1].endswith("save_credentials?return_response"))
        self.assertEqual(calls[0][2]["password"], password)
        self.assertNotIn(password, output + errors)

    def test_denied_search_exits_nonzero_and_preserves_structured_reason(self) -> None:
        code, output, _, calls = self.run_cli(
            ["search", "Example Series"],
            [
                {
                    "service_response": {
                        "status": "error",
                        "message": "Access challenge",
                        "requires_user_verification": True,
                        "results": [],
                    }
                }
            ],
        )
        self.assertEqual(code, 1)
        self.assertTrue(json.loads(output)["requires_user_verification"])
        self.assertEqual(calls[0][2]["verify_mode"], "none")

    def test_file_selection_routes_exact_indices_through_ha(self) -> None:
        code, _output, _, calls = self.run_cli(
            ["--via-ha", "select-files", "4", "0", "2", "--start"],
            [{"service_response": {"ok": True, "wanted": [0, 2], "started": True}}],
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            calls[0][2], {"torrent_id": 4, "wanted": [0, 2], "start": True}
        )


if __name__ == "__main__":
    unittest.main()
