"""Honor an observed bookmark clear without reviving another encode's resume."""

# Preserve standalone unittest discovery and concrete assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import copy
import importlib.util
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
JsonObject = dict[str, Any]


class NativeResumeClearTests(unittest.TestCase):
    """Run real native import and restoration with two provider-linked encodes."""

    @classmethod
    def setUpClass(cls) -> None:
        """Load only the media controller from this candidate."""
        spec = importlib.util.spec_from_file_location(
            "native_resume_clear", ROOT / "scripts/host/ha_kodi_media.py"
        )
        if spec is None or spec.loader is None:
            message = "media_fixture_unavailable"
            raise ImportError(message)
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        """Use separate native rows and catalogue state for every test."""
        temporary = tempfile.TemporaryDirectory(prefix="ha-native-resume-clear-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.catalog = self.media.MediaCatalog(
            self.base / "state",
            self.base / "library",
            self.base / "torrents",
            minimum_size=1,
        )
        self.rows = [self._row(1, 100, "2020-01-01"), self._row(2, 200, "2020-01-02")]
        self.setters: list[JsonObject] = []
        self.controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                self._rpc, None, None, lambda: True, lambda *_args, **_kwargs: None
            ),
        )
        clock = patch.object(self.media.time, "time", return_value=2_000_000_000)
        self.now = clock.start()
        self.addCleanup(clock.stop)

    def _row(self, native_id: int, position: int, day: str) -> JsonObject:
        path = self.base / f"Encode.{native_id}.mkv"
        path.write_bytes(b"complete synthetic video")
        return {
            "movieid": native_id,
            "file": str(path),
            "title": "Shared Movie",
            "year": 2020,
            "uniqueid": {"tmdb": "42"},
            "playcount": 0,
            "lastplayed": day + " 10:00:00",
            "resume": {"position": position, "total": 1800},
        }

    def _rpc(self, method: str, arguments: JsonObject) -> JsonObject:
        collections = {
            "VideoLibrary.GetTVShows": ("tvshows", []),
            "VideoLibrary.GetMovies": ("movies", self.rows),
            "VideoLibrary.GetEpisodes": ("episodes", []),
        }
        if method in collections:
            key, rows = collections[method]
            return {key: copy.deepcopy(rows), "limits": {"total": len(rows)}}
        if method == "VideoLibrary.SetMovieDetails":
            self.setters.append(copy.deepcopy(arguments))
            row = next(
                row for row in self.rows if row["movieid"] == arguments["movieid"]
            )
            for field in ("playcount", "lastplayed", "resume"):
                if field in arguments:
                    row[field] = copy.deepcopy(arguments[field])
            return {}
        message = "unexpected native operation: " + method
        raise AssertionError(message)

    def _establish(self) -> JsonObject:
        self.controller.import_library(restore=False)
        first, second = (self.catalog.find_path(row["file"]) for row in self.rows)
        self.assertEqual(first, second)
        self.assertEqual(len(self.catalog.state["items"]), 1)
        item = self.catalog.state["items"][first]
        self.assertEqual(item["progress"]["position"], 200)
        self.assertEqual(item["progress"]["playcount"], 0)
        self.assertEqual(self.setters, [])
        return item

    def _clear_and_restore(self, *, reverse: bool) -> None:
        item = self._establish()
        cleared = self.rows[0]
        cleared["resume"]["position"] = 0
        if reverse:
            self.rows.reverse()
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 0)
        self.assertEqual(item["progress"]["playcount"], 0)
        self.assertGreater(item["native_edit_at"], 0)
        self.assertEqual(cleared["resume"]["position"], 0)
        self.assertFalse(
            any(
                call["movieid"] == cleared["movieid"]
                and call["resume"]["position"] == 200
                for call in self.setters
            )
        )
        watermark = item["native_edit_at"]
        self.now.return_value += 30
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 0)
        self.assertEqual(item["native_edit_at"], watermark)

    def test_observed_clear_precedes_unchanged_newer_encode(self) -> None:
        """Keep a reset when the older encode is enumerated first."""
        self._clear_and_restore(reverse=False)

    def test_observed_clear_follows_unchanged_newer_encode(self) -> None:
        """Keep a reset when the older encode is enumerated last."""
        self._clear_and_restore(reverse=True)

    def test_first_zero_observation_does_not_clear_newer_resume(self) -> None:
        """An unseen zero is not an owner edit."""
        self.rows[0]["resume"]["position"] = 0
        item = self._establish()
        self.assertEqual(item.get("native_edit_at", 0), 0)
        self.assertEqual(item["progress"]["position"], 200)

    def test_unchanged_zero_observation_does_not_clear_newer_resume(self) -> None:
        """Repeated native zero remains distinct from an observed bookmark clear."""
        self.rows[0]["resume"]["position"] = 0
        item = self._establish()
        self.rows.reverse()
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 200)
        self.assertEqual(item.get("native_edit_at", 0), 0)
        self.assertTrue(all(call["resume"]["position"] == 200 for call in self.setters))

    def test_reused_native_id_at_different_file_is_not_a_bookmark_clear(self) -> None:
        """Retain the existing observed-file authority boundary."""
        item = self._establish()
        replacement = self._row(3, 0, "2020-01-01")
        replacement["movieid"] = self.rows[0]["movieid"]
        self.rows[0] = replacement
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 200)
        self.assertEqual(item.get("native_edit_at", 0), 0)

    def test_watched_count_decrease_still_owns_the_edit(self) -> None:
        """Retain the previous count-reset rule when position does not clear."""
        self.rows[0]["playcount"] = 1
        self.rows[1]["playcount"] = 1
        self.controller.import_library(restore=False)
        item = next(iter(self.catalog.state["items"].values()))
        self.assertEqual(item["progress"]["playcount"], 1)
        self.rows[0]["playcount"] = 0
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["playcount"], 0)
        self.assertEqual(item["progress"]["position"], 100)
        self.assertGreater(item["native_edit_at"], 0)

    def test_polling_accepts_a_later_edit_from_another_encode(self) -> None:
        """Accept a newly changed source after polling without native restoration."""
        for row in self.rows:
            row["lastplayed"] = ""
        item = self._establish()
        first, second = self.rows
        self.now.return_value += 10
        first["resume"]["position"] = 150
        self.controller.import_library(restore=False)
        self.assertEqual(item["progress"]["position"], 150)
        self.assertEqual(self.setters, [])
        first_edit = item["native_edit_at"]
        self.now.return_value += 10
        second["resume"]["position"] = 250
        self.controller.import_library(restore=False)
        self.assertEqual(item["progress"]["position"], 250)
        self.assertGreater(item["native_edit_at"], first_edit)
        self.assertEqual(self.setters, [])
        self.controller.import_library(restore=True)
        self.assertEqual([row["resume"]["position"] for row in self.rows], [250, 250])
        self.assertTrue(all(call["resume"]["position"] == 250 for call in self.setters))

    def test_equal_native_bookmark_receives_the_current_edit_watermark(self) -> None:
        """A synchronized copy needs no setter to retain its later edit authority."""
        first, second = self.rows
        second["resume"]["position"] = 150
        self.controller.import_library(restore=False)
        key = self.catalog.find_path(first["file"])
        item = self.catalog.state["items"][key]
        self.assertEqual(item["progress"]["position"], 150)
        self.now.return_value += 10
        first["resume"]["position"] = 150
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 150)
        self.assertEqual(self.setters, [])
        native_key = self.controller._native_key(second, "movies")
        self.assertGreater(item["native_edit_at"], 0)
        self.assertEqual(
            item["native_observations"][native_key]["edit_at"], item["native_edit_at"]
        )
        self.now.return_value += 10
        second["resume"]["position"] = 250
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 250)
        self.assertEqual([row["resume"]["position"] for row in self.rows], [250, 250])
        self.assertTrue(all(call["resume"]["position"] == 250 for call in self.setters))


if __name__ == "__main__":
    unittest.main()
