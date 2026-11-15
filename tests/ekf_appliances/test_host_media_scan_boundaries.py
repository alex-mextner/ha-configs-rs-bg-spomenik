"""Preserve pending native indexing across observed Kodi interruptions."""

# Existing discovery uses unittest and nonpackage sibling modules.
# ruff: noqa: PT009, PT027, INP001
import importlib.util
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


class NativeScanBoundaryTests(unittest.TestCase):
    """A process interruption cannot stand in for a completed library scan."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "media_scan_boundaries", ROOT / "scripts/host/ha_kodi_media.py"
        )
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-media-scan-test-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.catalog = self.media.MediaCatalog(
            self.base / "state", self.base / "library", self.base / "torrents"
        )
        self.catalog.state.update(pending_scan=["Movies"], scan_revision=7)
        self.catalog.save()
        self.state = {"running": True, "rpc_failed": False}
        self.clock = [0.0]
        self.scans = []

        def rpc(method: str, _arguments: dict[str, Any]) -> dict[str, Any]:
            if self.state["rpc_failed"]:
                message = "fixture_kodi_unavailable"
                raise OSError(message)
            if method == "XBMC.GetInfoBooleans":
                return {"Library.IsScanningVideo": False}
            if method == "VideoLibrary.Scan":
                self.scans.append(self.clock[0])
                return {}
            getters = {
                "VideoLibrary.GetMovies": "movies",
                "VideoLibrary.GetEpisodes": "episodes",
                "VideoLibrary.GetTVShows": "tvshows",
            }
            self.assertIn(method, getters)
            return {getters[method]: [], "limits": {"total": 0}}

        self.controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc,
                None,
                None,
                lambda: self.state["running"],
                lambda *_args, **_kwargs: None,
            ),
        )

    def test_observed_kodi_restart_resubmits_pending_scan(self) -> None:
        """OFF invalidates only volatile completion evidence, keeping pending work."""
        with patch.object(
            self.media.time, "monotonic", side_effect=lambda: self.clock[0]
        ):
            self.controller.index_pending()
            self.assertEqual(self.scans, [0])
            self.state["running"] = False
            self.clock[0] = 5
            self.controller.index_pending()
            self.assertEqual(self.catalog.state["pending_scan"], ["Movies"])
            self.assertIsNone(self.controller.scan_started)
            self.assertIsNone(self.controller.scan_revision)
            self.state["running"] = True
            self.clock[0] = 10
            self.controller.index_pending()
            self.assertEqual(self.scans, [0, 10])
            self.assertEqual(self.catalog.state["pending_scan"], ["Movies"])
            self.assertEqual(self.controller.last_result["indexing"], "scanning")
            self.clock[0] = 12
            self.controller.index_pending()
        self.assertEqual(self.scans, [0, 10])
        self.assertEqual(self.catalog.state["pending_scan"], [])
        self.assertEqual(self.controller.last_result["indexing"], "ready")

    def test_failed_native_rpc_does_not_prove_pending_scan_completed(self) -> None:
        """Lost continuity requires a fresh scan before pending work may clear."""
        with patch.object(
            self.media.time, "monotonic", side_effect=lambda: self.clock[0]
        ):
            self.controller.index_pending()
            self.state["rpc_failed"] = True
            self.clock[0] = 5
            self.controller.index_pending()
            self.assertEqual(self.catalog.state["pending_scan"], ["Movies"])
            self.assertIsNone(self.controller.scan_started)
            self.state["rpc_failed"] = False
            self.clock[0] = 10
            self.controller.index_pending()
        self.assertEqual(self.scans, [0, 10])
        self.assertEqual(self.catalog.state["pending_scan"], ["Movies"])
        self.assertEqual(self.controller.last_result["indexing"], "scanning")

    def test_monitor_off_between_due_scans_preserves_pending_work(self) -> None:
        """The actual five-second poll must invalidate an interrupted scan."""
        with (
            patch.object(
                self.media.time, "monotonic", side_effect=lambda: self.clock[0]
            ),
            patch.object(self.controller, "capture"),
        ):
            self.controller.index_pending()
            self.assertEqual(self.scans, [0])
            self.state["running"] = False
            self.clock[0] = 5
            imported = self.controller._poll_library(imported=True, due=False)
            self.assertFalse(imported)
            self.assertIsNone(self.controller.scan_started)
            self.assertIsNone(self.controller.scan_revision)
            self.assertEqual(self.catalog.state["pending_scan"], ["Movies"])
            self.state["running"] = True
            self.clock[0] = 10
            self.controller._poll_library(imported=imported, due=True)
        self.assertEqual(self.scans, [0, 10])
        self.assertEqual(self.catalog.state["pending_scan"], ["Movies"])
        self.assertEqual(self.controller.last_result["indexing"], "scanning")

    def test_monitor_import_interruption_requires_a_new_scan_before_clearing(
        self,
    ) -> None:
        """An import failure before index_pending also invalidates scan evidence."""
        with (
            patch.object(
                self.media.time, "monotonic", side_effect=lambda: self.clock[0]
            ),
            patch.object(self.controller, "capture"),
        ):
            self.assertTrue(self.controller._poll_library(imported=False, due=True))
            self.assertEqual(self.scans, [0])
            self.state["rpc_failed"] = True
            self.clock[0] = 5
            with self.assertRaisesRegex(OSError, "fixture_kodi_unavailable"):
                self.controller._poll_library(imported=True, due=True)
            interrupted = (self.controller.scan_started, self.controller.scan_revision)
            self.assertEqual(self.catalog.state["pending_scan"], ["Movies"])
            self.state["rpc_failed"] = False
            self.clock[0] = 10
            self.assertTrue(self.controller._poll_library(imported=True, due=True))
            self.assertEqual(self.scans, [0, 10])
            self.assertEqual(self.catalog.state["pending_scan"], ["Movies"])
            self.assertEqual(interrupted, (None, None))
            self.assertEqual(self.controller.last_result["indexing"], "scanning")
            self.clock[0] = 12
            self.controller._poll_library(imported=True, due=True)
        self.assertEqual(self.scans, [0, 10])
        self.assertEqual(self.catalog.state["pending_scan"], [])
        self.assertEqual(self.controller.last_result["indexing"], "ready")


if __name__ == "__main__":
    unittest.main()
