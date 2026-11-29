# Copyright (C) 2026 alex-mextner
"""Load the actual merged bridge bundle without household files or side effects."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))


class PhoneBundleImportTests(unittest.TestCase):
    """Catch missing runtime siblings and accidental startup work in the real entry."""

    def test_full_entry_registers_phone_routes_without_starting_any_transport(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="phone-full-bridge-") as directory:
            spec = importlib.util.spec_from_file_location(
                "phone_full_bridge_fixture", HOST / "ha-host-actions.py"
            )
            module = importlib.util.module_from_spec(spec)
            with (
                patch.object(Path, "home", return_value=Path(directory)),
                patch(
                    "subprocess.run", side_effect=AssertionError("actor during import")
                ),
                patch(
                    "subprocess.Popen",
                    side_effect=AssertionError("child during import"),
                ),
                patch(
                    "urllib.request.urlopen",
                    side_effect=AssertionError("network during import"),
                ),
            ):
                spec.loader.exec_module(module)
                capabilities = module.ROUTES[("GET", "/kodi/cast/capabilities")]()
            self.assertEqual(capabilities, {"protocol": 1, "ready": False})
            for route in (
                ("POST", "/kodi/cast"),
                ("POST", "/kodi/cast/event"),
                ("GET", "/kodi/cast/manifest"),
                ("POST", "/kodi/fireplace"),
            ):
                self.assertIn(route, module.ROUTES)
            self.assertIsNone(module._FIREPLACE)
