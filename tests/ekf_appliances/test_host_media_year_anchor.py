"""Movie-year and manual-episode continuation regressions without native services."""

# Keep the repository's nonpackage stdlib unittest discovery and real assertions.
# ruff: noqa: INP001, PT009
import importlib.util
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]


class MovieYearAndAnchorTests(unittest.TestCase):
    """Exercise actual ingestion, native history, and automatic selection."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "media_year_anchor_test", ROOT / "scripts/host/ha_kodi_media.py"
        )
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-media-year-anchor-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )

    def file(self, relative: str) -> Path:
        path = self.download / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 32)
        return path

    def item_for(self, path: Path) -> dict[str, Any]:
        return next(
            item
            for item in self.catalog.state["items"].values()
            if any(
                asset.get("source_path") == str(path)
                for asset in item.get("assets", {}).values()
            )
        )

    def movie(
        self, release: str, digest: str = "a" * 40, *, native_year: int | None = None
    ) -> dict[str, Any]:
        relative = release + "/Feature.mkv"
        path = self.file(relative)
        if native_year is not None:
            path.with_suffix(".nfo").write_text(
                f"<movie><title>Numeric title</title><year>{native_year}</year></movie>"
            )
        self.catalog.register_source({"hash": digest, "media_type": "movies"})
        return {
            "hashString": digest,
            "name": release,
            "downloadDir": str(self.download),
            "files": [{"name": relative, "length": 32, "bytesCompleted": 32}],
            "fileStats": [{"wanted": True, "bytesCompleted": 32}],
            "status": 0,
            "doneDate": 100,
        }

    def import_native_movie(self, title: str, year: int, native_id: int) -> None:
        row = {
            "movieid": native_id,
            "title": title,
            "year": year,
            "uniqueid": {"tmdb": str(native_id)},
            "file": str(self.root / "deleted" / f"{title}.mkv"),
            "playcount": 1,
            "lastplayed": "2026-11-13 20:00:00",
            "resume": {"position": 731, "total": 7200},
        }
        responses = {
            "VideoLibrary.GetTVShows": {"tvshows": []},
            "VideoLibrary.GetMovies": {"movies": [row]},
            "VideoLibrary.GetEpisodes": {"episodes": []},
        }

        def rpc(method: str, _params: dict[str, Any]) -> dict[str, Any]:
            self.assertIn(method, responses)
            return responses[method]

        services = self.media.MediaServices(
            rpc, Mock(), Mock(return_value=[]), Mock(return_value=False), Mock()
        )
        controller = self.media.MediaController(self.catalog, services)
        self.addCleanup(controller.close)
        controller.import_library()

    def test_numeric_movie_titles_reconcile_native_history(self) -> None:
        for native_id, title, year, digest in (
            (10, "1917", 2019, "a" * 40),
            (20, "2012", 2009, "b" * 40),
        ):
            with self.subTest(title=title, year=year):
                self.import_native_movie(title, year, native_id)
                torrent = self.movie(f"{title}.{year}.1080p", digest)
                self.catalog.ingest([torrent], now=100)
                selected = self.catalog.select("movies", torrent_hash=digest)
                item = self.catalog.state["items"][selected["content_key"]]
                self.assertEqual(item["year"], year)
                self.assertEqual(item["content_key"], f"movie:tmdb:{native_id}")
                self.assertEqual(item["progress"]["position"], 731)
                self.assertEqual(item["progress"]["playcount"], 1)

    def test_numeric_title_without_release_year_keeps_unknown_year(self) -> None:
        torrent = self.movie("1917.1080p")
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("movies")
        self.assertEqual(
            self.catalog.state["items"][selected["content_key"]]["year"], 0
        )

    def test_native_nfo_year_overrides_filename_candidates(self) -> None:
        torrent = self.movie("1917.2019.1080p", native_year=2021)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("movies")
        self.assertEqual(
            self.catalog.state["items"][selected["content_key"]]["year"], 2021
        )

    def test_ambiguous_recent_play_keeps_numbered_continuation_available(self) -> None:
        pilot = self.file("Show/Season 1/Pilot.mkv")
        episode = self.file("Show/Season 1/Show.S01E02.mkv")
        self.catalog.add_local([pilot, episode], "series")
        ambiguous = self.item_for(pilot)
        self.assertTrue(ambiguous["ambiguous"])
        self.catalog.progress(ambiguous["content_key"], position=10, total=100, now=200)
        self.assertEqual(self.catalog.select("series")["source_path"], str(episode))

    def test_ambiguous_play_preserves_numbered_historical_anchor(self) -> None:
        pilot = self.file("Show/Season 1/Pilot.mkv")
        episodes = [
            self.file(f"Show/Season 1/Show.S01E{number:02d}.mkv")
            for number in (1, 2, 3)
        ]
        self.catalog.add_local([pilot, *episodes], "series")
        anchor = self.item_for(episodes[1])
        self.catalog.progress(
            anchor["content_key"], position=0, total=100, playcount=1, now=100
        )
        episodes[1].unlink()
        ambiguous = self.item_for(pilot)
        self.catalog.progress(ambiguous["content_key"], position=10, total=100, now=200)
        self.assertEqual(self.catalog.select("series")["source_path"], str(episodes[2]))
