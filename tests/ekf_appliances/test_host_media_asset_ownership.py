"""Preserve task-owned links and historical identities across media corrections."""

# Preserve nonpackage discovery and real unittest assertions.
# ruff: noqa: PT009, PT027, INP001
from __future__ import annotations

import copy
import importlib.util
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
FIRST = "a" * 40
SECOND = "b" * 40
EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"


class AssetOwnershipTests(unittest.TestCase):
    """Owner edits and retired snapshots cannot seize a current media asset."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "asset_ownership_media", ROOT / "scripts/host/ha_kodi_media.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture_module_unavailable"
            raise ImportError(message)
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-asset-ownership-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )
        self.first = self.torrent(FIRST, 7, provider=10)
        self.catalog.ingest([self.first], now=200)
        self.original_key = self.key(FIRST)
        self.original_link = self.asset(FIRST)["library_path"]
        self.original_fingerprint = copy.deepcopy(self.asset(FIRST)["owned_link"])
        self.native_rows = [self.native_row(provider=10, watched=1, position=731)]
        self.controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                self.native_rpc,
                None,
                list,
                lambda: True,
                lambda *_args, **_kwargs: None,
            ),
        )
        self.controller.import_library()

    def write_nfo(self, path: Path, provider: int) -> None:
        path.with_suffix(".nfo").write_text(
            "<movie><title>Shared Movie</title><year>2020</year>"
            f'<uniqueid type="tmdb" default="true">{provider}</uniqueid></movie>'
        )

    def torrent(
        self, digest: str, native_id: int, *, provider: int, complete: bool = True
    ) -> dict[str, Any]:
        path = self.download / "Shared.Movie.2020.mkv"
        path.write_bytes(b"fixture video data" * 8)
        self.write_nfo(path, provider)
        size = path.stat().st_size
        completed = size if complete else 0
        self.catalog.register_source({"hash": digest, "media_type": "movies"})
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

    def key(self, digest: str) -> str:
        return self.catalog.state["torrents"][digest]["file_keys"]["0"]

    def asset(self, digest: str) -> dict[str, Any]:
        return self.catalog.state["items"][self.key(digest)]["assets"][digest + ":0"]

    def native_row(
        self, *, provider: int, watched: int, position: float
    ) -> dict[str, Any]:
        return {
            "movieid": 1,
            "file": self.original_link,
            "title": "Shared Movie",
            "year": 2020,
            "uniqueid": {"tmdb": str(provider)},
            "playcount": watched,
            "lastplayed": "",
            "resume": {"position": position, "total": 1800},
        }

    def native_rpc(self, method: str, _params: dict[str, Any]) -> dict[str, Any]:
        collections = {
            "VideoLibrary.GetTVShows": ("tvshows", []),
            "VideoLibrary.GetMovies": ("movies", self.native_rows),
            "VideoLibrary.GetEpisodes": ("episodes", []),
        }
        if method not in collections:
            return self.fail(f"Unexpected native mutation: {method}")
        name, rows = collections[method]
        return {name: copy.deepcopy(rows), "limits": {"total": len(rows)}}

    def correct_provider(self) -> str:
        self.write_nfo(self.download / self.first["files"][0]["name"], 20)
        self.catalog.ingest([self.first], now=201)
        corrected = self.key(FIRST)
        self.assertNotEqual(corrected, self.original_key)
        return corrected

    def move_download(self, torrent: dict[str, Any], *, provider: int) -> Path:
        destination = self.root / f"relocated-{torrent['id']}"
        destination.mkdir()
        name = torrent["files"][0]["name"]
        old = Path(torrent["downloadDir"]) / name
        moved = destination / name
        old.rename(moved)
        old.with_suffix(".nfo").rename(moved.with_suffix(".nfo"))
        self.write_nfo(moved, provider)
        torrent["downloadDir"] = str(destination)
        return moved

    def replacement(self) -> dict[str, Any]:
        second = self.torrent(SECOND, 8, provider=20, complete=False)
        self.catalog.ingest([second], now=202)
        self.assertFalse(self.asset(FIRST)["available"])
        return second

    def relocated_verified_copy(self, *, complete: bool = True) -> tuple[dict, Path]:
        moved = copy.deepcopy(self.first)
        directory = self.root / "verified-copy"
        directory.mkdir()
        path = directory / moved["files"][0]["name"]
        path.write_bytes(b"a" * moved["files"][0]["length"])
        self.write_nfo(path, 10)
        moved["downloadDir"] = str(directory)
        if not complete:
            moved["files"][0]["bytesCompleted"] = 0
            moved["fileStats"][0]["bytesCompleted"] = 0
            moved["status"] = 4
        return moved, path

    def test_provider_correction_preserves_owned_link_through_move(self) -> None:
        corrected = self.correct_provider()
        transferred = copy.deepcopy(self.asset(FIRST).get("owned_link"))
        moved = self.move_download(self.first, provider=20)
        result = self.catalog.ingest([self.first], now=203)
        self.assertEqual(result["errors"], [])
        selected = self.catalog.select_exact(corrected, FIRST, FIRST + ":0")
        self.assertEqual(Path(selected["library_path"]).resolve(), moved)
        self.assertEqual(transferred, self.original_fingerprint)
        self.assertEqual(
            self.catalog.state["items"][self.original_key]["progress"]["position"], 731
        )

    def test_stale_native_then_acknowledgement_keeps_corrected_asset(self) -> None:
        corrected = self.correct_provider()
        self.assertEqual(self.asset(FIRST)["library_path"], self.original_link)
        self.controller.import_library()
        self.catalog.ingest([self.first], now=203)
        selected = self.catalog.select_exact(corrected, FIRST, FIRST + ":0")
        self.assertEqual(selected["provider_ids"], {"tmdb": "20"})
        self.assertEqual(
            self.catalog.native_path_owner(self.original_link),
            (self.original_key, True),
        )
        self.native_rows = [self.native_row(provider=20, watched=0, position=0)]
        self.controller.import_library()
        self.catalog.ingest([self.first], now=204)
        self.catalog.ingest([self.first], now=205)
        selected = self.catalog.select_exact(corrected, FIRST, FIRST + ":0")
        self.assertEqual(selected["resume"]["position"], 0)
        self.assertEqual(
            set(self.catalog.state["items"]), {self.original_key, corrected}
        )
        active = [
            asset
            for item in self.catalog.state["items"].values()
            for asset in item["assets"].values()
            if asset.get("available")
        ]
        self.assertEqual(len(active), 1)
        self.assertEqual(
            self.catalog.state["items"][self.original_key]["progress"]["position"], 731
        )

    def test_verified_relocation_recovers_retired_asset_without_old_path_claim(
        self,
    ) -> None:
        second = self.replacement()
        second_key = self.key(SECOND)
        moved, path = self.relocated_verified_copy()
        self.catalog.ingest([moved], now=203)
        selected = self.catalog.select_exact(self.original_key, FIRST, FIRST + ":0")
        self.assertEqual(Path(selected["source_path"]), path)
        self.assertEqual(Path(selected["library_path"]).resolve(), path)
        self.catalog.ingest([self.first, second], now=204)
        selected = self.catalog.select_exact(self.original_key, FIRST, FIRST + ":0")
        self.assertEqual(Path(selected["source_path"]), path)
        self.assertEqual(self.key(SECOND), second_key)
        self.assertEqual(
            self.catalog.find_path(self.download / second["files"][0]["name"]),
            second_key,
        )
        self.assertFalse(self.asset(SECOND)["available"])

    def test_native_retirement_remains_bound_to_the_previous_location(self) -> None:
        original_path = self.asset(FIRST)["source_path"]
        row = self.native_row(provider=20, watched=0, position=0)
        row["file"] = original_path
        self.native_rows = [row]
        self.controller.import_library()
        replacement_key = self.catalog.find_path(original_path)
        self.assertNotEqual(replacement_key, self.original_key)
        moved, path = self.relocated_verified_copy()
        self.catalog.ingest([moved], now=203)
        selected = self.catalog.select_exact(self.original_key, FIRST, FIRST + ":0")
        self.assertEqual(Path(selected["source_path"]), path)
        self.catalog.ingest([self.first], now=204)
        selected = self.catalog.select_exact(self.original_key, FIRST, FIRST + ":0")
        self.assertEqual(Path(selected["source_path"]), path)
        self.assertEqual(self.catalog.find_path(original_path), replacement_key)

    def test_incomplete_copy_cannot_release_path_retirement(self) -> None:
        second = self.replacement()
        second_key = self.key(SECOND)
        moved, _path = self.relocated_verified_copy(complete=False)
        self.catalog.ingest([moved], now=203)
        with self.assertRaises(self.media.MediaError):
            self.catalog.select_exact(self.original_key, FIRST, FIRST + ":0")
        self.assertEqual(
            self.asset(FIRST)["source_path"],
            str(self.download / self.first["files"][0]["name"]),
        )
        self.assertEqual(
            self.catalog.find_path(self.download / second["files"][0]["name"]),
            second_key,
        )

    def test_owner_replaced_library_path_is_never_overwritten(self) -> None:
        corrected = self.correct_provider()
        library = Path(self.asset(FIRST)["library_path"])
        library.unlink()
        library.write_text("owner replacement")
        self.move_download(self.first, provider=20)
        result = self.catalog.ingest([self.first], now=203)
        self.assertEqual(result["errors"], ["MediaError"])
        self.assertEqual(library.read_text(), "owner replacement")
        with self.assertRaises(self.media.MediaError):
            self.catalog.select_exact(corrected, FIRST, FIRST + ":0")


if __name__ == "__main__":
    unittest.main()
