"""Keep compatible native unnumbered-episode history at its exact source path."""

# Preserve nonpackage unittest discovery and concrete assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import runpy
import unittest
from pathlib import Path
from typing import Any

JsonObject = dict[str, Any]
FIXTURES = runpy.run_path(
    str(Path(__file__).with_name("test_host_kodi_media_identity.py"))
)


class AmbiguousEpisodeHistoryTests(unittest.TestCase):
    """Import, remove a native row, and register the actual completed series file."""

    @classmethod
    def setUpClass(cls) -> None:
        FIXTURES["MediaIdentityTests"].setUpClass()

    def setUp(self) -> None:
        self.env = FIXTURES["MediaIdentityTests"](methodName="runTest")
        self.env.setUp()
        self.addCleanup(self.env.doCleanups)

    def _native(
        self,
        *,
        title: str = "Pilot",
        show: str = "Show",
        provider: str = "",
        season: int = -1,
    ) -> tuple[Path, str]:
        path = self.env.base / "downloads/Show/Pilot.mkv"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"completed unnumbered episode")
        rows = {
            "tvshows": [
                {
                    "tvshowid": 3,
                    "title": show,
                    "uniqueid": {"tvdb": provider} if provider else {},
                }
            ],
            "episodes": [
                {
                    "episodeid": 1,
                    "tvshowid": 3,
                    "file": str(path),
                    "title": title,
                    "showtitle": show,
                    "season": season,
                    "episode": -1,
                    "uniqueid": {},
                    "playcount": 0,
                    "lastplayed": "2026-01-01 12:00:00",
                    "resume": {"position": 731, "total": 2400},
                }
            ],
        }
        controller, writes = self.env.controller(rows)
        controller.import_library(restore=False)
        key = self.env.catalog.find_path(str(path))
        self.assertTrue(self.env.catalog.state["items"][key]["ambiguous"])
        self.assertEqual(
            self.env.catalog.state["items"][key]["progress"]["position"], 731
        )
        rows["episodes"] = []
        controller.import_library(restore=False)
        self.assertEqual(self.env.catalog.find_path(str(path)), key)
        self.assertEqual(writes, [])
        return path, key

    def _register(self, path: Path) -> str:
        digest = "a" * 40
        size = path.stat().st_size
        self.env.catalog.register_source({"hash": digest, "media_type": "series"})
        torrent = {
            "id": 7,
            "hashString": digest,
            "name": "Show",
            "downloadDir": str(path.parent),
            "addedDate": 10,
            "status": 6,
            "files": [{"name": path.name, "length": size, "bytesCompleted": size}],
            "fileStats": [{"wanted": True, "bytesCompleted": size}],
        }
        result = self.env.catalog.ingest([torrent], now=100)
        self.assertEqual(result["errors"], [])
        return self.env.catalog.state["torrents"][digest]["file_keys"]["0"]

    def _assert_separate(self, original: str, current: str) -> None:
        self.assertNotEqual(current, original)
        self.assertEqual(
            self.env.catalog.state["items"][original]["progress"]["position"], 731
        )
        self.assertEqual(
            self.env.catalog.state["items"][current]["progress"].get("position", 0), 0
        )

    def test_matching_unnumbered_episode_keeps_imported_resume(self) -> None:
        path, original = self._native()
        current = self._register(path)
        self.assertEqual(current, original)
        self.assertEqual(len(self.env.catalog.state["items"]), 1)
        self.assertEqual(
            self.env.catalog.state["items"][current]["progress"]["position"], 731
        )
        self.assertTrue(self.env.catalog.state["items"][current]["ambiguous"])
        self.assertIsNone(self.env.catalog.state["items"][current]["season"])
        self.assertIsNone(self.env.catalog.state["items"][current]["episode"])

    def test_known_specials_season_zero_keeps_its_library_folder(self) -> None:
        path, original = self._native(season=0)
        current = self._register(path)
        self.assertEqual(current, original)
        item = self.env.catalog.state["items"][current]
        self.assertEqual(item["season"], 0)
        self.assertTrue(item["ambiguous"])
        asset = item["assets"]["a" * 40 + ":0"]
        self.assertEqual(Path(asset["library_path"]).parent.name, "Season 00")
        self.assertEqual(item["progress"]["position"], 731)

    def test_incompatible_native_title_does_not_lend_history(self) -> None:
        path, original = self._native(title="Different episode")
        self._assert_separate(original, self._register(path))

    def test_incompatible_native_show_does_not_lend_history(self) -> None:
        path, original = self._native(show="Other Show")
        self._assert_separate(original, self._register(path))

    def test_disjoint_show_provider_does_not_lend_history(self) -> None:
        path, original = self._native(provider="42")
        nfo = path.parent / "tvshow.nfo"
        authored = (
            '<tvshow><title>Show</title><uniqueid type="tvdb">99</uniqueid></tvshow>'
        )
        nfo.write_text(authored)
        self._assert_separate(original, self._register(path))
        self.assertEqual(nfo.read_text(), authored)

    def test_same_title_at_another_path_does_not_lend_history(self) -> None:
        path, original = self._native()
        other = self.env.base / "downloads/Other/Pilot.mkv"
        other.parent.mkdir()
        other.write_bytes(path.read_bytes())
        self._assert_separate(original, self._register(other))


if __name__ == "__main__":
    unittest.main()
