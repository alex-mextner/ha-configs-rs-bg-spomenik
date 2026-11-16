"""Returning partial movie identity retains ownership and its own history."""

# Copyright (c) 2026 Home Generative Agent contributors
# Keep the fixture independent of the large KodiMediaTests test class.
# ruff: noqa: PT009, INP001
import copy
import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

JsonObject = dict[str, Any]
ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "scripts/host/ha_kodi_media.py"


class MovieProviderAcknowledgementTests(unittest.TestCase):
    """Exercise the real importer with isolated media files and strict RPC."""

    @classmethod
    def setUpClass(cls) -> None:
        """Load the isolated real media implementation once."""
        spec = importlib.util.spec_from_file_location("movie_provider_ack", MODULE)
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        """Create private files and a deterministic capacity boundary."""
        self.temp = tempfile.TemporaryDirectory(prefix="movie-provider-ack-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.download = self.base / "downloads"
        self.download.mkdir()
        self.archive = self.base / "transmission"
        self.archive.mkdir()
        capacity = patch.object(
            shutil,
            "disk_usage",
            return_value=SimpleNamespace(total=2 * 1024**4, used=1024**4, free=1024**4),
        )
        self.addCleanup(capacity.stop)
        capacity.start()
        self.catalog = self.media.MediaCatalog(
            self.base / "state", self.base / "library", self.archive, minimum_size=1
        )

    def controller(self, native: JsonObject) -> tuple[Any, list[JsonObject]]:
        """Accept only the native read and restore methods used by this scenario."""
        writes = []

        def rpc(method: str, arguments: JsonObject) -> Any:
            if method == "VideoLibrary.GetMovies":
                return {"movies": [native], "limits": {"total": 1}}
            if method == "VideoLibrary.GetEpisodes":
                return {"episodes": [], "limits": {"total": 0}}
            if method == "VideoLibrary.GetTVShows":
                return {"tvshows": [], "limits": {"total": 0}}
            self.assertEqual(method, "VideoLibrary.SetMovieDetails")
            writes.append(copy.deepcopy(arguments))
            return "OK"

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc, None, None, lambda: True, lambda *_args, **_kwargs: None
            ),
        )
        return controller, writes

    @staticmethod
    def stale_snapshot(asset: JsonObject) -> JsonObject:
        """Keep the original local snapshot present during catalogue refresh."""
        entry = {
            "name": Path(asset["source_path"]).name,
            "length": asset["length"],
            "bytesCompleted": asset["length"],
        }
        return {
            "hashString": asset["torrent_hash"],
            "name": asset["torrent_name"],
            "downloadDir": str(Path(asset["source_path"]).parent),
            "files": [entry],
            "fileStats": [{"wanted": True, "bytesCompleted": asset["length"]}],
            "status": 0,
        }

    def test_returning_partial_provider_reclaims_alias_and_keeps_history(self) -> None:
        """A retained provider must identify the owner after a partial return."""
        file = self.download / "Reset.Movie.2000.mkv"
        file.write_bytes(b"fixture video")
        self.catalog.add_local([file], "movies")
        selected = self.catalog.select("movies")
        original_key = selected["content_key"]
        native = {
            "movieid": 12,
            "title": "Reset Movie",
            "year": 2000,
            "file": selected["library_path"],
            "uniqueid": {"tmdb": "10", "imdb": "tt10"},
            "playcount": 1,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 731, "total": 6000},
        }
        controller, writes = self.controller(native)
        controller.import_library()
        original = self.catalog.state["items"][original_key]
        self.catalog.progress(
            original_key,
            position=731,
            total=6000,
            playcount=1,
            now=original["progress"]["lastplayed"],
        )
        original_progress = copy.deepcopy(original["progress"])
        original_assets = copy.deepcopy(original["assets"])
        snapshot = self.stale_snapshot(next(iter(original_assets.values())))
        controller.torrents = lambda: [snapshot]
        native.update(
            movieid=13,
            title="Replacement Movie",
            uniqueid={"tmdb": "20"},
            playcount=0,
            lastplayed="",
            resume={"position": 0, "total": 3000},
        )
        controller.import_library(restore=True)
        controller.refresh(scan=False)
        replacement_key = self.catalog.find_path(native["file"])
        self.assertNotEqual(replacement_key, original_key)
        replacement = self.catalog.state["items"][replacement_key]
        replacement_progress = copy.deepcopy(replacement["progress"])
        self.assertEqual(writes, [])

        native.update(movieid=14, title="Reset Movie", uniqueid={"imdb": "tt10"})
        controller.import_library(restore=True)
        controller.refresh(scan=False)
        self.assertEqual(self.catalog.find_path(native["file"]), original_key)
        self.assertEqual(len(self.catalog.state["items"]), 2)
        self.assertEqual(original["provider_ids"], {"tmdb": "10", "imdb": "tt10"})
        self.assertEqual(original["progress"], original_progress)
        self.assertEqual(replacement["provider_ids"], {"tmdb": "20"})
        self.assertEqual(replacement["progress"], replacement_progress)
        self.assertEqual(set(original["assets"]), set(original_assets))
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["movieid"], 14)
        self.assertEqual(writes[0]["playcount"], 1)
        self.assertEqual(writes[0]["resume"]["position"], 731)
        reloaded = self.media.MediaCatalog(
            self.base / "state", self.base / "library", self.archive, minimum_size=1
        )
        self.assertEqual(reloaded.find_path(native["file"]), original_key)
        self.assertEqual(
            reloaded.state["items"][original_key]["progress"], original_progress
        )
        self.assertEqual(
            reloaded.state["items"][replacement_key]["progress"], replacement_progress
        )

    def test_shared_partial_provider_cannot_reclaim_or_change_either_history(
        self,
    ) -> None:
        """An ID shared by both movies cannot distinguish the retired owner."""
        file = self.download / "Reset.Movie.2000.mkv"
        file.write_bytes(b"fixture video")
        self.catalog.add_local([file], "movies")
        selected = self.catalog.select("movies")
        original_key = selected["content_key"]
        native = {
            "movieid": 12,
            "title": "Reset Movie",
            "year": 2000,
            "file": selected["library_path"],
            "uniqueid": {"tmdb": "10", "imdb": "tt10"},
            "playcount": 1,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 731, "total": 6000},
        }
        controller, writes = self.controller(native)
        self.addCleanup(controller.close)
        controller.import_library(restore=False)
        original = self.catalog.state["items"][original_key]
        original_progress = copy.deepcopy(original["progress"])
        native.update(
            movieid=13,
            title="Replacement Movie",
            uniqueid={"tmdb": "20", "imdb": "tt10"},
            playcount=0,
            lastplayed="2026-01-02 12:00:00",
            resume={"position": 222, "total": 3000},
        )
        controller.import_library(restore=False)
        replacement_key = self.catalog.find_path(native["file"])
        self.assertNotEqual(replacement_key, original_key)
        replacement = self.catalog.state["items"][replacement_key]
        replacement_progress = copy.deepcopy(replacement["progress"])
        retained = {
            key: copy.deepcopy(self.catalog.state["items"][key])
            for key in (original_key, replacement_key)
        }
        native.update(
            movieid=14,
            title="Reset Movie",
            uniqueid={"imdb": "tt10"},
            lastplayed="2026-01-03 12:00:00",
            resume={"position": 999, "total": 3000},
        )
        result = controller.import_library(restore=False)
        self.assertEqual(result["movies"], 0)
        self.assertEqual(writes, [])
        self.assertEqual(self.catalog.find_path(native["file"]), replacement_key)
        self.assertEqual(original["progress"], original_progress)
        self.assertEqual(replacement["progress"], replacement_progress)
        reloaded = self.media.MediaCatalog(
            self.base / "state", self.base / "library", self.archive, minimum_size=1
        )
        self.assertEqual(reloaded.find_path(native["file"]), replacement_key)
        self.assertEqual(set(reloaded.state["items"]), set(retained))
        for key, previous in retained.items():
            # Import may prune obsolete native row IDs, but not movie evidence.
            previous.pop("native_observations", None)
            current = copy.deepcopy(reloaded.state["items"][key])
            current.pop("native_observations", None)
            self.assertEqual(current, previous)

    def test_providerless_file_history_cannot_reclaim_retired_movie(self) -> None:
        """Keep projected retained IDs from authorizing a movie ownership change."""
        file = self.download / "Reset.Movie.2000.mkv"
        file.write_bytes(b"fixture video")
        self.catalog.add_local([file], "movies")
        selected = self.catalog.select("movies")
        original_key = selected["content_key"]
        native = {
            "movieid": 12,
            "title": "Reset Movie",
            "year": 2000,
            "file": selected["library_path"],
            "uniqueid": {"tmdb": "10", "imdb": "tt10"},
            "playcount": 1,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 731, "total": 6000},
        }
        controller, writes = self.controller(native)
        self.addCleanup(controller.close)
        controller.import_library(restore=False)
        native.update(
            movieid=13,
            title="Replacement Movie",
            uniqueid={"tmdb": "20", "imdb": "tt10"},
            playcount=0,
            lastplayed="2026-01-02 12:00:00",
            resume={"position": 222, "total": 3000},
        )
        controller.import_library(restore=False)
        replacement_key = self.catalog.find_path(native["file"])
        self.assertNotEqual(replacement_key, original_key)
        self.assertEqual(len(self.catalog.state["items"]), 2)
        self.assertTrue(Path(native["file"]).exists())
        self.assertEqual(
            self.catalog.state["items"][original_key]["provider_ids"],
            {"tmdb": "10", "imdb": "tt10"},
        )
        self.assertEqual(
            self.catalog.state["items"][replacement_key]["provider_ids"],
            {"tmdb": "20", "imdb": "tt10"},
        )
        retained = copy.deepcopy(self.catalog.state["items"])
        history = {
            "file": native["file"],
            "playcount": 3,
            "lastplayed": "2026-01-03 12:00:00",
            "resume": {"position": 999, "total": 6000},
        }

        result = controller.import_file_history([history])

        self.assertEqual(result, {"files": 0, "watched": 0, "resume": 0})
        self.assertEqual(writes, [])
        self.assertEqual(self.catalog.find_path(native["file"]), replacement_key)
        self.assertEqual(self.catalog.state["items"], retained)
        reloaded = self.media.MediaCatalog(
            self.base / "state", self.base / "library", self.archive, minimum_size=1
        )
        self.assertEqual(reloaded.find_path(native["file"]), replacement_key)
        self.assertEqual(reloaded.state["items"], retained)
