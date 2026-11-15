# Preserve nonpackage discovery and real stdlib-unittest assertions.
# ruff: noqa: INP001, PT009, PT027
"""Retired aliases and interrupted symlink publication keep file ownership safe."""

from __future__ import annotations

import copy
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
FIRST = "a" * 40
SECOND = "b" * 40
EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"


class PublicationCrashError(BaseException):
    """Exit immediately after actual publication, before catalogue persistence."""


class LinkPublicationTests(unittest.TestCase):
    """Use real files, symlinks and saved catalogue reloads without native services."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "link_publication_media", ROOT / "scripts/host/ha_kodi_media.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture_module_unavailable"
            raise ImportError(message)
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-link-publication-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.catalog = self._load_catalog()
        self.first = self._torrent(FIRST, 7, provider=10, complete=True)

    def _load_catalog(self) -> Any:
        return self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )

    @staticmethod
    def _nfo(path: Path, provider: int) -> None:
        path.with_suffix(".nfo").write_text(
            "<movie><title>Shared Movie</title><year>2020</year>"
            f'<uniqueid type="tmdb" default="true">{provider}</uniqueid></movie>'
        )

    def _torrent(
        self, digest: str, native_id: int, *, provider: int, complete: bool
    ) -> dict[str, Any]:
        path = self.download / "Shared.Movie.2020.mkv"
        path.write_bytes((b"A" if digest == FIRST else b"B") * 128)
        self._nfo(path, provider)
        self.catalog.register_source({"hash": digest, "media_type": "movies"})
        size = path.stat().st_size
        completed = size if complete else 0
        return {
            "id": native_id,
            "hashString": digest,
            "_daemon_epoch": EPOCH,
            "_rpc_session": "fixture-session",
            "addedDate": 100 + native_id,
            "name": path.name,
            "downloadDir": str(self.download),
            "doneDate": 150 + native_id if complete else 0,
            "files": [{"name": path.name, "length": size, "bytesCompleted": completed}],
            "fileStats": [{"wanted": True, "bytesCompleted": completed}],
            "status": 6 if complete else 4,
        }

    def _asset(self) -> dict[str, Any]:
        key = self.catalog.state["torrents"][FIRST]["file_keys"]["0"]
        return self.catalog.state["items"][key]["assets"][FIRST + ":0"]

    def _move(self, name: str) -> Path:
        destination = self.root / name
        destination.mkdir()
        filename = self.first["files"][0]["name"]
        old = Path(self.first["downloadDir"]) / filename
        moved = destination / filename
        old.rename(moved)
        old.with_suffix(".nfo").rename(moved.with_suffix(".nfo"))
        self.first["downloadDir"] = str(destination)
        return moved

    def _crash_publication(self) -> Path:
        original = self.media._torrent_module.os.link
        published = []

        def publish(source: Any, destination: Any, **options: Any) -> None:
            original(source, destination, **options)
            if Path(source).is_symlink():
                published.append(Path(destination))
                raise PublicationCrashError

        with (
            patch.object(self.media._torrent_module.os, "link", side_effect=publish),
            self.assertRaises(PublicationCrashError),
        ):
            self.catalog.ingest([self.first], now=200)
        self.assertEqual(len(published), 1)
        self.assertTrue(published[0].is_symlink())
        return published[0]

    def _reload_and_move(self, name: str) -> Path:
        self.catalog = self._load_catalog()
        self.assertEqual(self.catalog.ingest([self.first], now=201)["errors"], [])
        moved = self._move(name)
        self.assertEqual(self.catalog.ingest([self.first], now=202)["errors"], [])
        selected = self.catalog.select("movies")
        self.assertEqual(Path(selected["library_path"]).resolve(), moved)
        self.assertEqual(selected["torrent_hash"], FIRST)
        return moved

    def test_retired_owned_alias_cannot_open_replacement_bytes(self) -> None:
        self.catalog.ingest([self.first], now=200)
        alias = Path(self._asset()["library_path"])
        self.assertEqual(alias.read_bytes(), b"A" * 128)
        replacement = self._torrent(SECOND, 8, provider=20, complete=False)
        self.catalog.ingest([replacement], now=201)
        self.assertFalse(self._asset()["available"])
        with self.assertRaises(FileNotFoundError):
            alias.read_bytes()
        self.assertFalse(alias.is_symlink())

    def test_retirement_preserves_an_owner_replacement(self) -> None:
        self.catalog.ingest([self.first], now=200)
        alias = Path(self._asset()["library_path"])
        alias.unlink()
        alias.write_text("owner replacement")
        before = alias.stat()
        replacement = self._torrent(SECOND, 8, provider=20, complete=False)
        self.catalog.ingest([replacement], now=201)
        self.assertEqual(alias.read_text(), "owner replacement")
        self.assertEqual(
            (alias.stat().st_dev, alias.stat().st_ino), (before.st_dev, before.st_ino)
        )

    def test_owner_change_during_capture_is_restored_without_overwrite(self) -> None:
        self.catalog.ingest([self.first], now=200)
        alias = Path(self._asset()["library_path"])
        replacement = self._torrent(SECOND, 8, provider=20, complete=False)
        original = Path.rename
        changed = []

        def replace_then_capture(path: Path, destination: Path) -> Path:
            if path == alias:
                path.unlink()
                path.write_text("owner during capture")
                changed.append(path.stat().st_ino)
            return original(path, destination)

        with patch.object(Path, "rename", replace_then_capture):
            self.catalog.ingest([replacement], now=201)
        self.assertEqual(len(changed), 1)
        self.assertEqual(alias.read_text(), "owner during capture")
        self.assertEqual(alias.stat().st_ino, changed[0])

    def test_retirement_retries_after_a_temporary_filesystem_failure(self) -> None:
        self.catalog.ingest([self.first], now=200)
        alias = Path(self._asset()["library_path"])
        replacement = self._torrent(SECOND, 8, provider=20, complete=False)
        original = Path.rename
        attempted = []

        def fail_capture(path: Path, destination: Path) -> Path:
            if path == alias:
                attempted.append(path)
                message = "fixture temporary capture failure"
                raise OSError(message)
            return original(path, destination)

        with patch.object(Path, "rename", fail_capture):
            self.assertEqual(
                self.catalog.ingest([replacement], now=201)["errors"], ["OSError"]
            )
        self.assertEqual(attempted, [alias])
        self.assertTrue(alias.is_symlink())
        self.assertEqual(self.catalog.ingest([replacement], now=202)["errors"], [])
        self.assertFalse(alias.is_symlink())

    def test_old_identity_cannot_retire_a_transferred_current_alias(self) -> None:
        self.catalog.ingest([self.first], now=200)
        old_key = self.catalog.state["torrents"][FIRST]["file_keys"]["0"]
        old_proof = copy.deepcopy(self._asset()["owned_link"])
        replacement = self._torrent(SECOND, 8, provider=20, complete=False)
        self.catalog.ingest([replacement], now=201)
        relocated = self.root / "corrected-copy"
        relocated.mkdir()
        source = relocated / self.first["files"][0]["name"]
        source.write_bytes(b"A" * 128)
        self._nfo(source, 30)
        self.first["downloadDir"] = str(relocated)
        self.assertEqual(self.catalog.ingest([self.first], now=202)["errors"], [])
        current = self._asset()
        alias = Path(current["library_path"])
        self.assertEqual(alias.resolve(), source)
        historical = self.catalog.state["items"][old_key]["assets"][
            "retired:" + FIRST + ":0"
        ]
        self.assertEqual(historical["superseded_asset_id"], SECOND + ":0")
        self.assertEqual(self.catalog.ingest([replacement], now=203)["errors"], [])
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.resolve(), source)
        self.assertEqual(alias.read_bytes(), b"A" * 128)
        self.assertEqual(historical["owned_link"], old_proof)

    def test_initial_publication_crash_recovers_proof_before_later_relocation(
        self,
    ) -> None:
        before = (self.root / "state/catalog.json").read_bytes()
        self._crash_publication()
        self.assertEqual((self.root / "state/catalog.json").read_bytes(), before)
        self._reload_and_move("after-initial-crash")
        self.assertEqual(
            self._asset()["owned_link"],
            self.catalog._link_fingerprint(Path(self._asset()["library_path"])),
        )

    def test_retarget_crash_recovers_new_proof_before_another_relocation(self) -> None:
        self.catalog.ingest([self.first], now=200)
        old_proof = copy.deepcopy(self._asset()["owned_link"])
        self._move("first-move")
        self._crash_publication()
        self._reload_and_move("second-move")
        self.assertNotEqual(self._asset()["owned_link"], old_proof)

    def test_matching_owner_link_after_crash_is_never_adopted(self) -> None:
        alias = self._crash_publication()
        target = alias.readlink()
        alias.unlink()
        alias.symlink_to(target)
        os.utime(alias, ns=(11, 22), follow_symlinks=False)
        replacement = self.catalog._link_fingerprint(alias)
        self.catalog = self._load_catalog()
        self.assertEqual(self.catalog.ingest([self.first], now=201)["errors"], [])
        self.assertNotEqual(self._asset().get("owned_link"), replacement)
        self._move("owner-link-move")
        self.assertEqual(
            self.catalog.ingest([self.first], now=202)["errors"], ["MediaError"]
        )
        self.assertEqual(self.catalog._link_fingerprint(alias), replacement)
