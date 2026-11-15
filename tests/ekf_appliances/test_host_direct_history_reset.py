"""Preserve newer encode progress when an older direct-file reset is unchanged."""

# Keep the existing nonpackage unittest harness and its real assertions.
# ruff: noqa: INP001, PT009
import copy
import importlib
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

JsonObject = dict[str, Any]
HOST = Path(__file__).resolve().parents[2] / "scripts/host"


class DirectHistoryResetTests(unittest.TestCase):
    """Use real snapshots, translation, imports, and persisted observations."""

    @classmethod
    def setUpClass(cls) -> None:
        sys.path.insert(0, str(HOST))
        try:
            cls.history = importlib.import_module("ha_kodi_media_history")
            cls.media = importlib.import_module("ha_kodi_media")
        finally:
            sys.path.remove(str(HOST))

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-direct-reset-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.files = [
            str(self.base / name) for name in ("Encode.A.mkv", "Encode.B.mkv")
        ]
        self.database = self.base / "MyVideos131.db"
        self.details = {file: self.progress(0) for file in self.files}
        self.calls = []
        self.clock = patch.object(self.media.time, "time", return_value=2_000_000_000)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self._open_catalog()
        self.controller.import_library()
        self.key = self.catalog.find_path(self.files[0])
        self.assertEqual(self.catalog.find_path(self.files[1]), self.key)
        self.assertEqual(len(self.catalog.state["items"]), 1)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.executescript(
                "CREATE TABLE path(idPath INTEGER PRIMARY KEY,strPath TEXT);"
                "CREATE TABLE files(idFile INTEGER PRIMARY KEY,idPath INTEGER,"
                "strFilename TEXT,playCount INTEGER,lastPlayed TEXT);"
                "CREATE TABLE bookmark(idBookmark INTEGER PRIMARY KEY,idFile INTEGER,"
                "type INTEGER,timeInSeconds REAL,totalTimeInSeconds REAL);"
            )
            connection.execute("INSERT INTO path VALUES(1,?)", (str(self.base) + "/",))
            for index, file in enumerate(self.files, 1):
                connection.execute(
                    "INSERT INTO files VALUES(?,1,?,0,'')", (index, Path(file).name)
                )
                connection.execute(
                    "INSERT INTO bookmark VALUES(?,?,1,0,2400)", (index, index)
                )

    @staticmethod
    def progress(position: float, *, count: int = 0, timestamp: int = 0) -> JsonObject:
        return {
            "playcount": count,
            "lastplayed": datetime.fromtimestamp(timestamp, UTC)
            .astimezone()
            .strftime("%Y-%m-%d %H:%M:%S")
            if timestamp
            else "",
            "resume": {"position": position, "total": 2400},
        }

    def _open_catalog(self) -> None:
        self.catalog = self.media.MediaCatalog(
            self.base / "state",
            self.base / "library",
            self.base / "torrents",
            minimum_size=1,
        )
        self.controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                self._rpc, None, None, lambda: True, lambda *_args, **_kwargs: None
            ),
        )

    def _rpc(self, method: str, params: JsonObject) -> JsonObject:
        if method == "Files.GetFileDetails":
            file = params["file"]
            self.calls.append(file)
            details = self.details[file]
            if details is None:
                message = "fixture_native_file_unavailable"
                raise self.history.MediaError(message)
            return {"filedetails": copy.deepcopy(details)}
        if method == "VideoLibrary.GetMovies":
            rows = [
                {
                    "movieid": index,
                    "file": file,
                    "title": "Same Movie",
                    "year": 2020,
                    "uniqueid": {"imdb": "tt0000001"},
                    **self.progress(0),
                }
                for index, file in enumerate(self.files, 1)
            ]
            return {"movies": rows, "limits": {"total": len(rows)}}
        field = {
            "VideoLibrary.GetEpisodes": "episodes",
            "VideoLibrary.GetTVShows": "tvshows",
        }.get(method)
        if field:
            return {field: [], "limits": {"total": 0}}
        message = f"Unexpected native operation: {method}"
        raise AssertionError(message)

    def _import_one(self, index: int, details: JsonObject) -> None:
        file = self.files[index]
        row = self.history.file_history_row((file, 0, "", 0, 2400), details)
        self.controller.import_file_history([row])

    def _newer_encode(self, *, position: float, count: int) -> None:
        self._import_one(1, self.progress(0))
        self.now.return_value = 2_000_000_030
        details = self.progress(position, count=count, timestamp=2_000_000_060)
        self.details[self.files[0]] = details
        self._import_one(0, details)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                "UPDATE files SET playCount=?,lastPlayed=? WHERE idFile=1",
                (count, details["lastplayed"]),
            )
            connection.execute(
                "UPDATE bookmark SET timeInSeconds=? WHERE idFile=1", (position,)
            )
        progress = self.catalog.state["items"][self.key]["progress"]
        self.assertEqual(progress["position"], position)
        self.assertEqual(progress["playcount"], count)

    def _assert_repeat_preserves_progress(self) -> None:
        item = self.catalog.state["items"][self.key]
        expected = copy.deepcopy(item["progress"])
        watermark = item["native_edit_at"]
        self.now.return_value = 2_000_000_120
        self.calls.clear()
        result = self.history.import_native_files(
            self.controller, self.database, self.base / "checkpoints"
        )
        self.assertEqual(result["files"], 2)
        self.assertEqual(self.calls, self.files)
        for field in ("position", "playcount", "lastplayed"):
            self.assertEqual(item["progress"][field], expected[field])
        self.assertEqual(item["native_edit_at"], watermark)
        self._open_catalog()
        self.assertIn(self.key, self.catalog.state["items"])
        for field in ("position", "playcount", "lastplayed"):
            self.assertEqual(
                self.catalog.state["items"][self.key]["progress"][field],
                expected[field],
            )

    def test_unchanged_reset_does_not_erase_newer_encode_resume(self) -> None:
        self._newer_encode(position=731, count=0)
        self._assert_repeat_preserves_progress()
        self._assert_repeat_preserves_progress()

    def test_unchanged_offline_reset_does_not_erase_newer_watched_encode(self) -> None:
        self._newer_encode(position=0, count=1)
        self.details[self.files[1]] = None
        self._assert_repeat_preserves_progress()

    def test_new_observed_reset_still_clears_progress(self) -> None:
        self._newer_encode(position=731, count=0)
        self.now.return_value = 2_000_000_090
        self._import_one(1, self.progress(900, count=1, timestamp=2_000_000_100))
        self.assertEqual(
            self.catalog.state["items"][self.key]["progress"]["playcount"], 1
        )
        self.now.return_value = 2_000_000_120
        self._import_one(1, self.progress(0))
        progress = self.catalog.state["items"][self.key]["progress"]
        self.assertEqual(progress["position"], 0)
        self.assertEqual(progress["playcount"], 0)

    def test_first_direct_reset_remains_authoritative(self) -> None:
        self._import_one(0, self.progress(731, count=1, timestamp=2_000_000_010))
        self.now.return_value = 2_000_000_030
        self._import_one(1, self.progress(0))
        progress = self.catalog.state["items"][self.key]["progress"]
        self.assertEqual(progress["position"], 0)
        self.assertEqual(progress["playcount"], 0)


if __name__ == "__main__":
    unittest.main()
