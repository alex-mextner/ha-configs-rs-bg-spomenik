# Copyright (C) 2026 alex-mextner
"""Protect unrelated files when a frontend artifact path is a symlink."""

import importlib.util
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "vacuum_frontend_setup",
    Path(__file__).parents[1] / "scripts" / "ha_setup_vacuum_frontend.py",
)
SETUP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SETUP)


class FrontendSetupTests(unittest.TestCase):
    """Exercise real filesystem links without downloading an asset."""

    def test_in_checkout_artifact_symlink_is_preserved_and_refused(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vacuum-setup-test-") as folder:
            root = Path(folder)
            target = root / "unrelated.js"
            target.write_bytes(b"unrelated content")
            link = root / "map-card.js"
            link.symlink_to(target)
            destination = SETUP.inside(root, "map-card.js")

            self.assertTrue(destination.is_symlink())
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                SETUP.obtain_asset({}, destination, None)
            self.assertEqual(target.read_bytes(), b"unrelated content")
            self.assertTrue(link.is_symlink())

    def test_symlink_escape_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vacuum-setup-test-") as folder:
            root = Path(folder) / "checkout"
            root.mkdir()
            (root / "escape").symlink_to(folder)
            with self.assertRaisesRegex(RuntimeError, "outside"):
                SETUP.inside(root, "escape/map-card.js")


if __name__ == "__main__":
    unittest.main()
