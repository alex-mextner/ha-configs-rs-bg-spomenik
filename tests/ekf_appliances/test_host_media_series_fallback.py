# Preserve the repository's nonpackage stdlib-unittest assertions.
# ruff: noqa: INP001, PT009, PT027
"""Automatic series fallback preserves real pending continuations and scope."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"
FIRST, SECOND, THIRD = "a" * 40, "b" * 40, "c" * 40


class SeriesFallbackTests(unittest.TestCase):
    """Select from real catalogue ingestion, progress and native retirement."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "series_fallback_media", ROOT / "scripts/host/ha_kodi_media.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture_module_unavailable"
            raise ImportError(message)
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-series-fallback-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.download = self.directory / "downloads"
        self.download.mkdir()
        self.catalog = self.media.MediaCatalog(
            self.directory / "state",
            self.directory / "library",
            self.directory / "archive",
            minimum_size=1,
        )

    def _show(
        self, digest: str, title: str, *, counts: tuple[int, int] = (1, 1), done: int
    ) -> dict[str, Any]:
        episodes, completed = counts
        files, stats = [], []
        for episode in range(1, episodes + 1):
            name = f"{title}/Season 1/{title}.S01E{episode:02d}.mkv"
            finished = episode <= completed
            if finished:
                path = self.download / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x" * 128)
            files.append(
                {"name": name, "length": 128, "bytesCompleted": 128 if finished else 0}
            )
            stats.append({"wanted": True, "bytesCompleted": 128 if finished else 0})
        torrent = {
            "id": int(digest[0], 16) + 1,
            "hashString": digest,
            "_daemon_epoch": EPOCH,
            "_rpc_session": "fixture-session",
            "name": title,
            "downloadDir": str(self.download),
            "files": files,
            "fileStats": stats,
            "addedDate": 10,
            "doneDate": done,
            "status": 6 if completed == episodes else 4,
        }
        self.catalog.register_source(
            {"hash": digest, "media_type": "series", "source_name": title}
        )
        self.assertEqual(self.catalog.ingest([torrent], now=done)["errors"], [])
        return torrent

    def _item(self, digest: str, episode: int = 1) -> dict[str, Any]:
        key = self.catalog.state["torrents"][digest]["file_keys"][str(episode - 1)]
        return self.catalog.state["items"][key]

    def _progress(
        self, digest: str, episode: int = 1, *, position: int = 0, now: int = 400
    ) -> None:
        self.catalog.progress(
            self._item(digest, episode)["content_key"],
            position=position,
            total=1200,
            playcount=0 if position else 1,
            now=now,
        )

    def _downloaded_choices(self) -> None:
        self._show(SECOND, "Beta", counts=(2, 2), done=300)
        self._show(THIRD, "Gamma", done=200)
        self._progress(SECOND, position=30, now=150)
        self._progress(THIRD, position=60, now=200)

    def test_exhausted_anchor_chooses_latest_completed_show_and_its_resume(
        self,
    ) -> None:
        self._show(FIRST, "Alpha", counts=(2, 2), done=100)
        self._downloaded_choices()
        self._progress(FIRST, 2)
        selected = self.catalog.select("series")
        self.assertEqual(selected["torrent_hash"], SECOND)
        self.assertEqual(selected["episode"], 1)
        self.assertEqual(selected["resume"]["position"], 30)
        for options in ({"torrent_hash": FIRST}, {"root": self.download / "Alpha"}):
            with (
                self.subTest(options=options),
                self.assertRaisesRegex(
                    self.media.MediaError, "next_episode_not_downloaded"
                ),
            ):
                self.catalog.select("series", **options)

    def test_deleted_previously_complete_history_does_not_block_fallback(self) -> None:
        first = self._show(FIRST, "Alpha", counts=(2, 2), done=100)
        self._downloaded_choices()
        self._progress(FIRST, position=321)
        for entry, stats in zip(first["files"], first["fileStats"], strict=True):
            (self.download / entry["name"]).unlink()
            entry["bytesCompleted"] = 0
            stats["bytesCompleted"] = 0
        self.catalog.ingest([first], now=500)
        self.assertEqual(self.catalog.select("series")["torrent_hash"], SECOND)
        self.assertEqual(self._item(FIRST)["progress"]["position"], 321)

    def test_ambiguous_manual_history_does_not_become_automatic_anchor(self) -> None:
        pilot = self.download / "Manual/Season 1/Pilot.mkv"
        pilot.parent.mkdir(parents=True)
        pilot.write_bytes(b"x" * 128)
        self.catalog.add_local([pilot], "series")
        key = self.catalog.find_path(str(pilot))
        self.assertTrue(self.catalog.state["items"][key]["ambiguous"])
        self.catalog.progress(key, position=10, total=100, now=400)
        self._show(SECOND, "Beta", done=300)
        self._show(THIRD, "Gamma", done=200)
        self.assertEqual(self.catalog.select("series")["torrent_hash"], SECOND)

    def test_unfinished_current_episode_still_downloading_blocks_fallback(self) -> None:
        self._show(FIRST, "Alpha", counts=(1, 0), done=100)
        self._downloaded_choices()
        self._progress(FIRST, position=120)
        with self.assertRaisesRegex(
            self.media.MediaError, "next_episode_not_downloaded"
        ):
            self.catalog.select("series")

    def test_retired_incomplete_episode_does_not_block_fallback(self) -> None:
        self._show(FIRST, "Alpha", counts=(2, 1), done=100)
        self._downloaded_choices()
        self._progress(FIRST)
        pending = next(iter(self._item(FIRST, 2)["assets"].values()))
        row = {
            "movieid": 1,
            "file": pending["source_path"],
            "title": "Replacement",
            "year": 2020,
            "uniqueid": {"tmdb": "900"},
            "playcount": 0,
            "lastplayed": "",
            "resume": {"position": 0, "total": 0},
        }

        def rpc(method: str, _params: dict[str, Any]) -> dict[str, Any]:
            fields = {
                "VideoLibrary.GetTVShows": ("tvshows", []),
                "VideoLibrary.GetMovies": ("movies", [row]),
                "VideoLibrary.GetEpisodes": ("episodes", []),
            }
            self.assertIn(method, fields)
            name, rows = fields[method]
            return {name: rows, "limits": {"total": len(rows)}}

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc, None, list, lambda: True, lambda *_args, **_kwargs: None
            ),
        )
        controller.import_library()
        self.assertTrue(pending["superseded_by"])
        self.assertEqual(self.catalog.select("series")["torrent_hash"], SECOND)
