"""Keep the deploy closure tied to package records, including diverted loaders."""

from __future__ import annotations

import importlib.util
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "airplay_runtime_manifest",
    Path(__file__).resolve().parents[2] / "scripts/ci/record_airplay_runtime.py",
)
manifest = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manifest)


class PackageOwnerTests(unittest.TestCase):
    """Debian's diversion explanations must never become apt package arguments."""

    def test_diverted_aarch64_loader_uses_actual_package_record(self) -> None:
        path = "/usr/lib/ld-linux-aarch64.so.1"
        result = subprocess.CompletedProcess(
            [],
            0,
            "diversion by libc6 from: " + path + "\n"
            "diversion by libc6 to: /usr/lib/ld-linux-aarch64.so.1.usr-is-merged\n"
            "libc6:arm64: " + path + "\n",
        )
        with patch.object(manifest.subprocess, "run", return_value=result):
            self.assertEqual(manifest.package_owner(Path(path)), "libc6:arm64")

    def test_explanation_without_package_record_fails_closed(self) -> None:
        result = subprocess.CompletedProcess(
            [], 0, "diversion by libc6 from: /usr/lib/ld-linux-aarch64.so.1\n"
        )
        with (
            patch.object(manifest.subprocess, "run", return_value=result),
            self.assertRaisesRegex(RuntimeError, "Unowned runtime dependency"),
        ):
            manifest.package_owner(Path("/usr/lib/ld-linux-aarch64.so.1"))

    def test_package_record_must_match_the_requested_file(self) -> None:
        result = subprocess.CompletedProcess(
            [], 0, "libc6:arm64: /usr/lib/unrelated.so\n"
        )
        with (
            patch.object(manifest.subprocess, "run", return_value=result),
            self.assertRaisesRegex(RuntimeError, "Unowned runtime dependency"),
        ):
            manifest.package_owner(Path("/usr/lib/ld-linux-aarch64.so.1"))
