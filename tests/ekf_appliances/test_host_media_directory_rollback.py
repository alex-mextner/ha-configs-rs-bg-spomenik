"""Preserve concurrent owner directories during catalogue-link rollback."""

# Existing test discovery uses unittest and nonpackage sibling imports.
# ruff: noqa: PT009, PT027, INP001
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


class SimulatedCrash(BaseException):
    """Interrupt the real ingest immediately before its final state save."""


class DirectoryRollbackTests(unittest.TestCase):
    """Only restore into an absent destination and always retain recovery data."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "directory_rollback_media", ROOT / "scripts/host/ha_kodi_media.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture media module unavailable"
            raise RuntimeError(message)
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-directory-rollback-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "torrents",
            minimum_size=1,
        )
        self.source = self.root / "source.mkv"
        self.source.write_bytes(b"original media")
        self.destination = self.root / "library" / "owned.mkv"
        self.asset: dict[str, Any] = {
            "source_path": str(self.source),
            "library_path": str(self.destination),
            "available": True,
        }
        self.catalog._link_asset(self.asset)
        self.owner_inode: int | None = None
        self.replacement_inode: int | None = None

    def capture_with_owner_directory(self, *, replacement: bool = False) -> Any:
        """Swap the link after its fingerprint check, before actual capture."""
        original = Path.rename

        def rename(path: Path, target: Path) -> Path:
            if path == self.destination:
                path.unlink()
                path.mkdir()
                (path / "owner.txt").write_text("first owner")
                self.owner_inode = path.stat().st_ino
                result = original(path, target)
                if replacement:
                    path.mkdir()
                    (path / "later.txt").write_text("second owner")
                    self.replacement_inode = path.stat().st_ino
                return result
            return original(path, target)

        return patch.object(Path, "rename", new=rename)

    def test_owner_directory_is_restored_with_same_inode(self) -> None:
        with self.capture_with_owner_directory():
            retired = self.catalog._retire_library_link(self.asset)
        self.assertFalse(retired)
        self.assertEqual(self.destination.stat().st_ino, self.owner_inode)
        self.assertEqual((self.destination / "owner.txt").read_text(), "first owner")
        self.assertNotIn("link_recovery", self.asset)

    def test_later_replacement_is_not_overwritten(self) -> None:
        with self.capture_with_owner_directory(replacement=True):
            retired = self.catalog._retire_library_link(self.asset)
        self.assertFalse(retired)
        self.assertEqual(self.destination.stat().st_ino, self.replacement_inode)
        self.assertEqual((self.destination / "later.txt").read_text(), "second owner")
        recovery = Path(self.asset["link_recovery"])
        self.assertEqual(recovery.stat().st_ino, self.owner_inode)
        self.assertEqual((recovery / "owner.txt").read_text(), "first owner")

    def test_rollback_error_keeps_a_recovery_location(self) -> None:
        with (
            self.capture_with_owner_directory(),
            patch.object(
                self.catalog,
                "_restore_moved_link",
                side_effect=PermissionError("fixture rollback refused"),
            ),
            self.assertRaisesRegex(PermissionError, "rollback refused"),
        ):
            self.catalog._retire_library_link(self.asset)
        recovery = Path(self.asset["link_recovery"])
        self.assertEqual(recovery.stat().st_ino, self.owner_inode)
        self.assertEqual((recovery / "owner.txt").read_text(), "first owner")
        self.assertFalse(self.destination.exists())

    def test_flush_failure_records_the_actual_restored_location(self) -> None:
        original = self.catalog._sync_link_directory

        def flush(path: Path) -> None:
            if self.owner_inode is not None and self.destination.is_dir():
                message = "fixture flush failed"
                raise OSError(message)
            original(path)

        with (
            self.capture_with_owner_directory(),
            patch.object(type(self.catalog), "_sync_link_directory", side_effect=flush),
            self.assertRaisesRegex(OSError, "flush failed"),
        ):
            self.catalog._retire_library_link(self.asset)
        self.assertEqual(Path(self.asset["link_recovery"]), self.destination)
        self.assertEqual(self.destination.stat().st_ino, self.owner_inode)
        self.assertEqual((self.destination / "owner.txt").read_text(), "first owner")

    def prepare_catalogued_replacement(self) -> tuple[dict[str, Any], str]:
        digest = "a" * 40
        self.source.with_suffix(".nfo").write_text(
            "<movie><title>Same</title><year>2020</year>"
            '<uniqueid type="tmdb" default="true">10</uniqueid></movie>'
        )
        self.catalog.register_source({"hash": digest, "media_type": "movies"})
        length = self.source.stat().st_size
        torrent = {
            "id": 7,
            "hashString": digest,
            "name": "Same.2020",
            "downloadDir": str(self.root),
            "addedDate": 10,
            "doneDate": 100,
            "files": [
                {"name": self.source.name, "length": length, "bytesCompleted": length}
            ],
            "fileStats": [{"wanted": True, "bytesCompleted": length}],
            "status": 6,
        }
        self.catalog.ingest([torrent], now=100)
        key = self.catalog.state["torrents"][digest]["file_keys"]["0"]
        self.asset = self.catalog.state["items"][key]["assets"][digest + ":0"]
        self.destination = Path(self.asset["library_path"])
        self.source.with_suffix(".nfo").write_text(
            "<movie><title>Same</title><year>2020</year>"
            '<uniqueid type="tmdb" default="true">20</uniqueid></movie>'
        )
        torrent.update(id=8, hashString="b" * 40, doneDate=200)
        return torrent, key

    def test_real_ingest_saves_recovery_mapping_after_rollback_failure(self) -> None:
        torrent, old_key = self.prepare_catalogued_replacement()
        with (
            self.capture_with_owner_directory(),
            patch.object(
                self.catalog, "_restore_moved_link", side_effect=PermissionError
            ),
        ):
            result = self.catalog.ingest([torrent], now=200)
        self.assertEqual(result["errors"], ["PermissionError"])
        fresh = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "torrents",
            minimum_size=1,
        )
        saved = fresh.state["items"][old_key]["assets"]["a" * 40 + ":0"]
        recovery = Path(saved["link_recovery"])
        self.assertEqual(recovery.stat().st_ino, self.owner_inode)
        self.assertEqual((recovery / "owner.txt").read_text(), "first owner")

    def test_interrupted_save_keeps_a_durable_capture_to_destination_receipt(
        self,
    ) -> None:
        torrent, _old_key = self.prepare_catalogued_replacement()
        with (
            self.capture_with_owner_directory(),
            patch.object(
                self.catalog, "_restore_moved_link", side_effect=PermissionError
            ),
            patch.object(self.catalog, "save", side_effect=SimulatedCrash),
            self.assertRaises(SimulatedCrash),
        ):
            self.catalog.ingest([torrent], now=200)
        recovery = Path(self.asset["link_recovery"])
        receipts = [
            json.loads(path.read_text())
            for path in (self.root / "state" / "link-receipts").glob("*.json")
        ]
        matches = [
            row
            for row in receipts
            if row["destination"] == str(self.destination)
            and row["fingerprint"].get("kind") == "recovery-intent"
            and row["fingerprint"].get("captured_path") == str(recovery)
        ]
        self.assertEqual(len(matches), 1)
        self.assertEqual(
            matches[0]["fingerprint"]["expected_link"], self.asset["owned_link"]
        )
        self.assertEqual(recovery.stat().st_ino, self.owner_inode)
        self.assertEqual((recovery / "owner.txt").read_text(), "first owner")

    def test_recovery_journal_failure_prevents_any_capture(self) -> None:
        before = self.destination.lstat().st_ino
        with (
            patch.object(
                self.catalog,
                "_record_link_publication",
                side_effect=OSError("fixture journal full"),
            ),
            patch.object(Path, "rename") as move,
            self.assertRaisesRegex(OSError, "journal full"),
        ):
            self.catalog._retire_library_link(self.asset)
        move.assert_not_called()
        self.assertTrue(self.destination.is_symlink())
        self.assertEqual(self.destination.lstat().st_ino, before)
        self.assertEqual(self.source.read_bytes(), b"original media")
