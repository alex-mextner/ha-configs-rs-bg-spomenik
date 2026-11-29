"""Check real standalone entrypoint logs and a rejected incomplete distribution."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class ScriptLogTests(unittest.TestCase):
    """Logging starts before config or packaging work and preserves useful status."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="airplay-log-proof-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def logs(self, text: str) -> list[str]:
        paths = set(
            re.findall(
                r"log=(/tmp/(?:ha-airplay|airplay-package)[^\s]*/run\.log)", text
            )
        )
        self.assertTrue(paths, text)
        contents = []
        for value in sorted(paths):
            path = Path(value)
            self.assertEqual(path.parent.parent, Path("/tmp"))  # noqa: S108 - asserting the required private log location.
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            contents.append(path.read_text())
            self.addCleanup(shutil.rmtree, path.parent)
        return contents

    def invoke(
        self, path: Path, args: list[str], environment: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603 - fixed tracked script and controlled fixture arguments.
            [sys.executable, "-I", "-S", str(path), *args],
            check=False,
            text=True,
            capture_output=True,
            timeout=15,
            env=environment,
        )

    def test_relay_logs_help_before_configuration_and_preserves_zero_exit(self) -> None:
        result = self.invoke(ROOT / "scripts/host/ha_airplay_receiver.py", ["--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.logs(result.stderr)[0]
        self.assertIn("stage=start", log)
        self.assertIn("stage=complete rc=0", log)
        self.assertIn("elapsed=", log)

    def test_invalid_private_configuration_is_logged_without_its_secret(self) -> None:
        secret = secrets.token_hex(16)
        config = self.directory / "private.json"
        config.write_text(json.dumps({"token": secret, "host_url": "invalid"}))
        config.chmod(0o600)
        result = self.invoke(
            ROOT / "scripts/host/ha_airplay_receiver.py", ["--config", str(config)]
        )
        self.assertEqual(result.returncode, 1)
        log = self.logs(result.stderr)[0]
        self.assertIn("stage=failed error_class=", log)
        self.assertIn("frame file=", log)
        self.assertIn("stage=complete rc=1", log)
        self.assertNotIn(secret, log + result.stderr + result.stdout)

    def test_incomplete_verified_native_bundle_fails_with_its_private_log(self) -> None:
        output = self.directory / "output"
        output.mkdir(mode=0o700)
        (output / "receipt.json").write_text(
            json.dumps({"status": "native-callback-contract-verified"})
        )
        environment = {
            **os.environ,
            "UXPLAY_OUTPUT": str(output),
            "GITHUB_SHA": "a" * 40,
            "GITHUB_RUN_ID": "synthetic",
            "GITHUB_RUN_ATTEMPT": "1",
        }
        result = subprocess.run(  # noqa: S603 - exact CI packager with synthetic, private output only.
            [sys.executable, str(ROOT / "scripts/ci/package_airplay_artifact.py")],
            check=False,
            text=True,
            capture_output=True,
            timeout=15,
            env=environment,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        logs = self.logs(result.stderr)
        self.assertTrue(any("stage=complete rc=1" in value for value in logs))
        manifest = json.loads((output / "artifact/artifact-manifest.json").read_text())
        self.assertFalse(manifest["complete"])
        self.assertIn("uxplay", manifest["missing"])
        self.assertFalse(manifest["deployment_approved"])
        self.assertTrue((output / "artifact/script-logs/airplay-package.log").is_file())
