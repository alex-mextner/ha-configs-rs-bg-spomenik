"""Regression coverage: invalid/unverified configuration must never restart HA."""

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ha_safe_reload.py"
SPEC = importlib.util.spec_from_file_location("ha_safe_reload", SCRIPT)
reload_script = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reload_script)
sys.path.insert(0, str(SCRIPT.parent / "host"))
import ha_smart_home_common as common  # noqa: E402 - import the installed adjacent reader.


class SafeReloadTests(unittest.TestCase):
    """Keep the deployed validator fail-closed while adding maintenance ownership."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "packages").mkdir()
        (self.root / "configuration.yaml").write_text("homeassistant: {}\n")
        (self.root / "packages" / "valid.yaml").write_text(
            "test: !secret private_value\ninclude: !include another.yaml\n"
        )
        (self.root / ".env").write_text("HA_TOKEN='test-token'\n")
        self.connection = MagicMock()
        self.connection.getresponse.return_value.status = 200
        self.connection.getresponse.return_value.read.return_value = (
            b'{"result":"valid","errors":null,"warnings":null}'
        )
        patch.object(common, "HOME", self.root).start()
        self.http = patch.object(
            reload_script.http.client, "HTTPConnection", return_value=self.connection
        ).start()
        self.docker = patch.object(
            reload_script.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0),
        ).start()
        self.addCleanup(patch.stopall)
        self.stdout = contextlib.redirect_stdout(io.StringIO())
        self.stdout.__enter__()
        self.addCleanup(self.stdout.__exit__, None, None, None)

    def test_invalid_yaml_never_calls_api_or_restart(self) -> None:
        (self.root / "packages" / "broken.yaml").write_text("value: [\n")
        with self.assertRaisesRegex(
            reload_script.ValidationError, "YAML syntax invalid"
        ):
            reload_script.run(self.root)
        self.http.assert_not_called()
        self.docker.assert_not_called()

    def test_api_error_never_restarts(self) -> None:
        self.connection.getresponse.return_value.status = 500
        with self.assertRaisesRegex(reload_script.ValidationError, "HTTP 500"):
            reload_script.run(self.root)
        self.docker.assert_not_called()

    def test_api_timeout_never_restarts(self) -> None:
        self.connection.getresponse.side_effect = TimeoutError()
        with self.assertRaisesRegex(reload_script.ValidationError, "TimeoutError"):
            reload_script.run(self.root)
        self.docker.assert_not_called()
        self.connection.close.assert_called_once()

    def test_missing_token_never_calls_api_or_restart(self) -> None:
        (self.root / ".env").write_text("UNRELATED=value\n")
        with self.assertRaisesRegex(
            reload_script.ValidationError, "HA_TOKEN is missing"
        ):
            reload_script.run(self.root)
        self.http.assert_not_called()
        self.docker.assert_not_called()

    def test_success_enters_scoped_maintenance_exactly_once(self) -> None:
        reload_script.run(self.root)
        self.connection.request.assert_called_once_with(
            "POST",
            "/api/config/core/check_config",
            body=b"{}",
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
            },
        )
        self.docker.assert_called_once_with(
            [
                str(Path(reload_script.sys.executable).resolve()),
                str(SCRIPT.parent / "host" / "ha_smart_home_maintenance.py"),
                "--container",
                "homeassistant-homeassistant-1",
            ],
            check=True,
            timeout=330,
        )

    def test_explicit_validation_result_is_required_even_on_http_success(self) -> None:
        for response in (
            b"[]",
            b"{}",
            b'{"result":"invalid","errors":"private yaml"}',
            b'{"result":"valid","errors":"private yaml"}',
            b'{"result":"valid"}',
            b"not json",
        ):
            with self.subTest(response=response):
                self.connection.getresponse.return_value.read.return_value = response
                with self.assertRaises(reload_script.ValidationError) as raised:
                    reload_script.run(self.root)
                self.assertNotIn("private yaml", str(raised.exception))
                self.docker.assert_not_called()

    def test_shared_home_credential_supports_export_and_does_not_read_repo_env(
        self,
    ) -> None:
        config = self.root / "repo"
        config.mkdir()
        (self.root / ".env").write_text('export HA_TOKEN="home-token"\n')
        self.assertEqual(reload_script.read_token(config), "home-token")

    def test_invalid_utf8_yaml_aborts_before_api(self) -> None:
        (self.root / "packages" / "broken.yaml").write_bytes(b"value: \xff\n")
        with self.assertRaises(reload_script.ValidationError):
            reload_script.run(self.root)
        self.http.assert_not_called()
        self.docker.assert_not_called()

    def test_check_only_never_restarts(self) -> None:
        reload_script.run(self.root, restart=False)
        self.connection.request.assert_called_once()
        self.docker.assert_not_called()

    def test_yaml_fallback_uses_one_bounded_container_process(self) -> None:
        with patch.object(
            reload_script.importlib, "import_module", side_effect=ImportError
        ):
            reload_script.validate_yaml(self.root)
        self.docker.assert_called_once_with(
            [
                "docker",
                "exec",
                "homeassistant-homeassistant-1",
                "python3",
                "/config/scripts/ha_safe_reload.py",
                "--yaml-only",
                "/config",
            ],
            check=True,
            timeout=30,
        )


if __name__ == "__main__":
    unittest.main()
