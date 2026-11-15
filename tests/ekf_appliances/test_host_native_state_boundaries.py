"""Exercise complete Kodi responses and stable-file playback observations."""

# Match this repository's nonpackage unittest discovery and assertions.
# ruff: noqa: INP001, PT009, PT027
from __future__ import annotations

import copy
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class JsonResponse(io.BytesIO):
    """Readable bounded HTTP response with the real context manager behavior."""

    status = 200


class PlaybackRpc:
    """Simulate a playlist transition between independently read native fields."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.current = rows[0]["file"]
        self.transition = False
        self.position = {"minutes": 15, "seconds": 1, "milliseconds": 250}
        self.writes: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, method: str, params: dict[str, Any]) -> Any:
        library = {
            "VideoLibrary.GetTVShows": {"tvshows": []},
            "VideoLibrary.GetEpisodes": {"episodes": []},
            "VideoLibrary.GetMovies": {"movies": self.rows},
        }
        if method in library:
            return library[method]
        if method == "Player.GetActivePlayers":
            return [{"playerid": 1, "type": "video"}]
        if method == "Player.GetItem":
            return {"item": {"file": self.current}}
        if method == "Player.GetProperties":
            if self.transition:
                self.current = self.rows[1]["file"]
                self.position = {"seconds": 5}
                self.transition = False
            return {"time": self.position, "totaltime": {"minutes": 20}, "speed": 1}
        if method == "Files.GetFileDetails":
            message = "fixture_previous_file_unavailable"
            raise RuntimeError(message)
        if method.startswith("VideoLibrary.Set"):
            self.writes.append((method, params))
            return "OK"
        raise AssertionError(method)


class FirstClockRpc(PlaybackRpc):
    """Return final exact-file history without an initialized player clock."""

    def __init__(self, rows: list[dict[str, Any]], *, indexed: bool) -> None:
        super().__init__(rows)
        self.current = rows[1]["file"]
        self.indexed = indexed
        self.playing = True
        self.final_reads = 0

    def index_rows(self) -> None:
        """Expose the same native file rows in the indexed library."""
        self.indexed = True
        for index, row in enumerate(self.rows):
            row["movieid"] = index + 1

    def __call__(self, method: str, params: dict[str, Any]) -> Any:
        if method == "Player.GetActivePlayers" and not self.playing:
            return []
        if method == "Player.GetProperties":
            return {"time": {}, "totaltime": {}, "speed": 1}
        if method == "Files.GetFileDetails":
            if params["file"] != self.current:
                message = "wrong_final_file"
                raise AssertionError(message)
            self.final_reads += 1
            return {"filedetails": self.rows[1]}
        if method == "VideoLibrary.GetMovies" and not self.indexed:
            return {"movies": []}
        return super().__call__(method, params)


class EditWatermarkRpc(FirstClockRpc):
    """Keep final file details separate from a later indexed native edit."""

    def __init__(self, rows: list[dict[str, Any]], *, indexed: bool) -> None:
        super().__init__(rows, indexed=indexed)
        rows[0]["movieid"] = 1
        if indexed:
            rows[1]["movieid"] = 2
        self.final_details = copy.deepcopy(rows[1])

    def _file_details(self, params: dict[str, Any]) -> dict[str, Any]:
        if params["file"] != self.current:
            message = "wrong_final_file"
            raise AssertionError(message)
        self.final_reads += 1
        return {"filedetails": copy.deepcopy(self.final_details)}

    def _set_movie_details(self, params: dict[str, Any]) -> str:
        self.writes.append(("VideoLibrary.SetMovieDetails", copy.deepcopy(params)))
        row = next(row for row in self.rows if row.get("movieid") == params["movieid"])
        for field in ("playcount", "lastplayed", "resume"):
            if field in params:
                row[field] = copy.deepcopy(params[field])
        return "OK"

    def __call__(self, method: str, params: dict[str, Any]) -> Any:
        if method == "VideoLibrary.GetMovies":
            return {
                "movies": copy.deepcopy([row for row in self.rows if "movieid" in row])
            }
        if method == "Files.GetFileDetails":
            return self._file_details(params)
        if method == "VideoLibrary.SetMovieDetails":
            return self._set_movie_details(params)
        return super().__call__(method, params)


class NativeStateBoundaryTests(unittest.TestCase):
    """Run production routing and reconciliation against isolated I/O boundaries."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "host_native_state_boundaries", ROOT / "scripts/host/ha-host-actions.py"
        )
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)
        cls.media = cls.host._media_module

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="native-state-fixture-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def movie_catalogue(self) -> tuple[Any, list[dict[str, Any]]]:
        download = self.root / "downloads"
        download.mkdir()
        archive = self.root / "transmission"
        archive.mkdir()
        catalog = self.media.MediaCatalog(
            self.root / "state", self.root / "library", archive, minimum_size=1
        )
        torrents = []
        for number, title in enumerate(("First.Film.2020", "Second.Film.2021")):
            filename = title + ".mkv"
            (download / filename).write_bytes(b"x" * 1024)
            torrents.append(
                {
                    "id": number + 1,
                    "hashString": ("a" if number == 0 else "b") * 40,
                    "name": title,
                    "downloadDir": str(download),
                    "files": [
                        {"name": filename, "length": 1024, "bytesCompleted": 1024}
                    ],
                    "fileStats": [{"wanted": True, "bytesCompleted": 1024}],
                    "status": 6,
                    "addedDate": 10,
                    "doneDate": 20,
                    "labels": [],
                }
            )
        catalog.ingest(torrents, now=100)
        items = list(catalog.state["items"].values())
        self.assertEqual(len(items), 2)
        rows = []
        for number, item in enumerate(items):
            asset = next(iter(item["assets"].values()))
            rows.append(
                {
                    "movieid": number + 1,
                    "title": item["title"],
                    "year": item["year"],
                    "file": asset["library_path"],
                    "playcount": 0,
                    "lastplayed": "",
                    "resume": {"position": 900 if number == 0 else 0, "total": 1200},
                }
            )
        return catalog, rows

    def controller(self) -> tuple[Any, PlaybackRpc, list[str]]:
        catalog, rows = self.movie_catalogue()
        rpc = PlaybackRpc(rows)
        services = self.media.MediaServices(rpc, None, list, lambda: True, Mock())
        controller = self.media.MediaController(catalog, services)
        controller.import_library(restore=False)
        keys = [catalog.find_path(row["file"]) for row in rows]
        self.assertTrue(all(keys))
        return controller, rpc, keys

    def test_large_library_page_reaches_real_media_rpc_intact(self) -> None:
        movies = [
            {"movieid": index, "file": "/" + "x" * 1976 + str(index)}
            for index in range(40)
        ]
        encoded = json.dumps({"jsonrpc": "2.0", "result": {"movies": movies}}).encode()
        self.assertGreater(len(encoded), 65536)
        response = JsonResponse(encoded)
        with patch.object(self.host.urllib.request, "urlopen", return_value=response):
            result = self.host._media_rpc("VideoLibrary.GetMovies", {})
        self.assertEqual(result["movies"], movies)

    def test_oversized_response_is_explicitly_rejected(self) -> None:
        encoded = json.dumps({"result": "x" * MAX_RESPONSE_BYTES}).encode()
        response = JsonResponse(encoded)
        with (
            patch.object(self.host.urllib.request, "urlopen", return_value=response),
            self.assertRaisesRegex(ValueError, "^kodi_rpc_response_too_large$"),
        ):
            self.host._media_rpc("VideoLibrary.GetMovies", {})

    def test_native_error_remains_a_failed_media_response(self) -> None:
        response = JsonResponse(b'{"error":{"code":-32602}}')
        with (
            patch.object(self.host.urllib.request, "urlopen", return_value=response),
            self.assertRaisesRegex(self.host.MediaError, "^kodi_rpc_failed$"),
        ):
            self.host._media_rpc("VideoLibrary.GetMovies", {})

    def test_falsey_malformed_hashes_do_not_expand_selection(self) -> None:
        for invalid in (False, 0, [], {}):
            with (
                self.subTest(value=invalid),
                patch.object(self.host, "transmission_torrents") as torrents,
            ):
                with self.assertRaisesRegex(
                    self.host.MediaError, "^invalid_torrent_hash$"
                ):
                    self.host._selection_torrent_hash({"torrent_hash": invalid})
                torrents.assert_not_called()

    def test_optional_and_valid_hashes_keep_existing_meaning(self) -> None:
        for payload in ({}, {"torrent_hash": None}, {"torrent_hash": ""}):
            with self.subTest(payload=payload):
                self.assertIsNone(self.host._selection_torrent_hash(payload))
        self.assertEqual(
            self.host._selection_torrent_hash({"torrent_hash": "A" * 40}), "a" * 40
        )

    def test_invalid_manual_hash_cannot_play_an_unrelated_ready_movie(self) -> None:
        controller, _rpc, _keys = self.controller()
        with (
            patch.object(self.host, "KODI_MEDIA_ENABLED", new=True),
            patch.object(self.host, "_new_power_guard", return_value=Mock()),
            patch.object(self.host, "_media_controller", return_value=controller),
            patch.object(self.host, "kodi_media_play") as play,
        ):
            with self.assertRaisesRegex(self.host.MediaError, "^invalid_torrent_hash$"):
                self.host.kodi_play_path(
                    {"path": str(self.root / "downloads"), "torrent_hash": False}
                )
            play.assert_not_called()

    def test_playlist_transition_cannot_overwrite_previous_resume(self) -> None:
        controller, rpc, keys = self.controller()
        first, second = keys
        controller.active = {
            "key": first,
            "file": rpc.rows[0]["file"],
            "position": 900,
            "total": 1200,
            "playcount": 0,
        }
        rpc.transition = True
        controller.capture()
        self.assertEqual(
            controller.catalog.state["items"][first]["progress"]["position"], 900
        )
        self.assertIsNone(controller.active)
        controller.import_library(restore=True)
        self.assertEqual(
            controller.catalog.state["items"][first]["progress"]["position"], 900
        )
        wrong_first_writes = [
            params
            for _method, params in rpc.writes
            if params.get("movieid") == 1 and params["resume"]["position"] != 900
        ]
        self.assertEqual(wrong_first_writes, [])
        controller.capture()
        self.assertEqual(
            controller.catalog.state["items"][second]["progress"]["position"], 5
        )
        self.assertEqual(
            controller.catalog.state["items"][first]["progress"]["position"], 900
        )

    def test_stable_file_capture_preserves_fractional_seconds(self) -> None:
        controller, _rpc, keys = self.controller()
        controller.capture()
        self.assertEqual(
            controller.catalog.state["items"][keys[0]]["progress"]["position"],
            901.25,
        )

    def _first_zero_clock_then_stop(self, *, indexed: bool, watched: bool) -> None:
        case = self.root / f"indexed-{indexed}-watched-{watched}"
        case.mkdir()
        file = case / "Clip.2020.mkv"
        file.write_bytes(b"complete synthetic video")
        catalog = self.media.MediaCatalog(
            case / "state", case / "library", case / "archive", minimum_size=1
        )
        row = {
            "movieid": 1,
            "file": str(file),
            "title": "Clip",
            "year": 2020,
            "uniqueid": {"tmdb": "700"},
            "playcount": 0,
            "lastplayed": "",
            "resume": {"position": 900, "total": 1200},
        }
        playing = True
        calls: list[str] = []

        def rpc(method: str, params: dict[str, Any]) -> Any:
            calls.append(method)
            library = {
                "VideoLibrary.GetTVShows": {"tvshows": []},
                "VideoLibrary.GetEpisodes": {"episodes": []},
                "VideoLibrary.GetMovies": {"movies": [row] if indexed else []},
            }
            if method in library:
                return library[method]
            if method == "Player.GetActivePlayers":
                return [{"playerid": 1, "type": "video"}] if playing else []
            if method == "Player.GetItem":
                return {"item": {"file": str(file)}}
            if method == "Player.GetProperties":
                return {"time": {}, "totaltime": {}, "speed": 1}
            if method == "Files.GetFileDetails":
                self.assertEqual(params["file"], str(file))
                return {
                    "filedetails": {
                        "playcount": int(watched),
                        "resume": {"position": 0, "total": 0 if watched else 1200},
                    }
                }
            raise AssertionError(method)

        controller = self.media.MediaController(
            catalog, self.media.MediaServices(rpc, None, list, lambda: True, Mock())
        )
        if indexed:
            controller.import_library(restore=False)
        else:
            catalog.add_local([file], "movies")
            controller.import_file_history([row])
        key = catalog.find_path(file)
        self.assertIsNotNone(key)
        self.assertEqual(catalog.state["items"][key]["progress"]["position"], 900)
        before = dict(catalog.state["items"][key]["progress"])
        controller.capture()
        self.assertEqual(catalog.state["items"][key]["progress"], before)
        initial_active = controller.active
        self.assertNotIn("Files.GetFileDetails", calls)
        playing = False
        controller.capture()
        self.assertEqual(calls.count("Files.GetFileDetails"), 1)
        self.assertIsNotNone(initial_active)
        self.assertEqual(initial_active["key"], key)
        self.assertEqual(initial_active["file"], str(file))
        self.assertIsNone(controller.active)
        progress = catalog.state["items"][key]["progress"]
        self.assertEqual(progress["position"], 0)
        self.assertEqual(progress["playcount"], int(watched))
        self.assertEqual(progress["total"], 1200)
        if not indexed:
            self.assertNotIn("VideoLibrary.GetMovies", calls)

    def test_first_zero_clock_retains_final_native_history(self) -> None:
        """Capture a final reset or watched count even before the first clock."""
        for indexed in (False, True):
            for watched in (False, True):
                with self.subTest(indexed=indexed, watched=watched):
                    self._first_zero_clock_then_stop(indexed=indexed, watched=watched)

    def _stale_zero_after_capture(self, *, confirmed_clock: bool) -> None:
        files = [self.root / name for name in ("Encode.A.mkv", "Encode.B.mkv")]
        for file in files:
            file.write_bytes(b"complete synthetic video")
        rows = [
            {
                "movieid": index + 1,
                "file": str(file),
                "title": "Shared Movie",
                "year": 2020,
                "uniqueid": {"tmdb": "42"},
                "playcount": 0,
                "lastplayed": "2020-01-02 10:00:00" if index == 0 else "",
                "resume": {"position": 731 if index == 0 else 0, "total": 2400},
            }
            for index, file in enumerate(files)
        ]
        playing = True
        sampled = confirmed_clock
        calls: list[str] = []

        def rpc(method: str, params: dict[str, Any]) -> Any:
            calls.append(method)
            collections = {
                "VideoLibrary.GetTVShows": {"tvshows": []},
                "VideoLibrary.GetEpisodes": {"episodes": []},
                "VideoLibrary.GetMovies": {"movies": rows},
            }
            if method in collections:
                return collections[method]
            if method == "Player.GetActivePlayers":
                return [{"playerid": 1, "type": "video"}] if playing else []
            if method == "Player.GetItem":
                return {"item": {"file": str(files[1])}}
            if method == "Player.GetProperties":
                return {
                    "time": {"seconds": 5} if sampled else {},
                    "totaltime": {"minutes": 40} if sampled else {},
                    "speed": 1,
                }
            if method == "Files.GetFileDetails":
                self.assertEqual(params["file"], str(files[1]))
                return {"filedetails": rows[1]}
            raise AssertionError(method)

        catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )
        controller = self.media.MediaController(
            catalog, self.media.MediaServices(rpc, None, list, lambda: True, Mock())
        )
        controller.import_library(restore=False)
        key = catalog.find_path(files[1])
        self.assertEqual(key, catalog.find_path(files[0]))
        item = catalog.state["items"][key]
        self.assertEqual(item["progress"]["position"], 731)
        observed = item["native_observations"]["movies:2"]["progress"].copy()
        self.assertEqual(observed["position"], 0)
        controller.capture()
        if confirmed_clock:
            self.assertEqual(item["progress"]["position"], 5)
            sampled = False
            controller.capture()
        before = item["progress"].copy()
        self.assertIsNotNone(controller.active)
        self.assertEqual(controller.active["file"], str(files[1]))
        playing = False
        controller.capture()
        self.assertIsNone(controller.active)
        self.assertEqual(calls.count("Files.GetFileDetails"), 1)
        if confirmed_clock:
            self.assertEqual(item["progress"]["position"], 0)
        else:
            self.assertEqual(item["progress"], before)
            self.assertEqual(item["progress"]["position"], 731)
            self.assertEqual(
                item["native_observations"]["movies:2"]["progress"], observed
            )
            self.assertEqual(
                json.loads(catalog.path.read_text())["items"][key]["progress"], before
            )

    def test_first_zero_rejects_unchanged_other_encode_bookmark(self) -> None:
        self._stale_zero_after_capture(confirmed_clock=False)

    def test_confirmed_clock_survives_later_zero_before_finalization(self) -> None:
        self._stale_zero_after_capture(confirmed_clock=True)

    def _fresh_final_timestamp(
        self, *, indexed: bool, newer_catalogue: bool = False
    ) -> None:
        files = [self.root / name for name in ("Encode.A.mkv", "Encode.B.mkv")]
        for file in files:
            file.write_bytes(b"complete synthetic video")
            file.with_suffix(".nfo").write_text(
                "<movie><title>Shared Movie</title><year>2020</year>"
                '<uniqueid type="tmdb" default="true">42</uniqueid></movie>'
            )
        rows = [
            {
                "file": str(file),
                "title": "Shared Movie",
                "year": 2020,
                "uniqueid": {"tmdb": "42"},
                "playcount": 0,
                "lastplayed": "2020-01-02 10:00:00" if index == 0 else "",
                "resume": {"position": 731 if index == 0 else 0, "total": 2400},
            }
            for index, file in enumerate(files)
        ]
        rpc = FirstClockRpc(rows, indexed=indexed)
        catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )
        controller = self.media.MediaController(
            catalog, self.media.MediaServices(rpc, None, list, lambda: True, Mock())
        )
        if indexed:
            rpc.index_rows()
            controller.import_library(restore=False)
        else:
            catalog.add_local(files, "movies")
            controller.import_file_history(rows)
        key = catalog.find_path(files[1])
        self.assertEqual(key, catalog.find_path(files[0]))
        item = catalog.state["items"][key]
        self.assertEqual(item["progress"]["position"], 731)
        observed_key = controller._native_key(rows[1], "movies")
        observed = item["native_observations"][observed_key]["progress"].copy()
        self.assertEqual(observed["position"], 0)
        controller.capture()
        self.assertEqual(item["progress"]["position"], 731)
        self.assertFalse(controller.active["clock_confirmed"])
        self.assertEqual(rpc.final_reads, 0)
        rows[1]["lastplayed"] = "2020-01-03 10:00:00"
        if newer_catalogue:
            catalog.progress(
                key,
                position=900,
                total=2400,
                playcount=0,
                now=self.media._played_at("2020-01-04 10:00:00"),
            )
        rpc.playing = False
        controller.capture()
        self.assertEqual(rpc.final_reads, 1)
        self.assertIsNone(controller.active)
        expected = 900 if newer_catalogue else 0
        self.assertEqual(item["progress"]["position"], expected)
        self.assertEqual(item["progress"]["playcount"], 0)
        saved = json.loads(catalog.path.read_text())
        self.assertEqual(saved["items"][key]["progress"], item["progress"])
        if newer_catalogue:
            self.assertEqual(
                item["native_observations"][observed_key]["progress"], observed
            )
            return
        catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )
        self.assertEqual(catalog.state, saved)
        rpc.index_rows()
        controller = self.media.MediaController(
            catalog, self.media.MediaServices(rpc, None, list, lambda: True, Mock())
        )
        controller.import_library(restore=True)
        self.assertEqual(catalog.state["items"][key]["progress"]["position"], 0)
        self.assertTrue(rpc.writes)
        self.assertTrue(
            all(params["resume"]["position"] == 0 for _method, params in rpc.writes)
        )
        self.assertEqual(
            json.loads(catalog.path.read_text())["items"][key]["progress"]["position"],
            0,
        )

    def test_first_zero_accepts_fresh_indexed_file_timestamp(self) -> None:
        self._fresh_final_timestamp(indexed=True)

    def test_first_zero_accepts_fresh_unindexed_file_timestamp(self) -> None:
        self._fresh_final_timestamp(indexed=False)

    def test_final_timestamp_cannot_replace_newer_catalogue_progress(self) -> None:
        self._fresh_final_timestamp(indexed=False, newer_catalogue=True)

    def _edit_watermark_catalogue(self, *, indexed: bool) -> tuple[Any, Any, str]:
        files = [self.root / name for name in ("Encode.A.mkv", "Encode.B.mkv")]
        rows = []
        for index, file in enumerate(files):
            file.write_bytes(b"complete synthetic video")
            file.with_suffix(".nfo").write_text(
                "<movie><title>Shared Movie</title><year>2020</year>"
                '<uniqueid type="tmdb" default="true">42</uniqueid></movie>'
            )
            rows.append(
                {
                    "file": str(file),
                    "title": "Shared Movie",
                    "year": 2020,
                    "uniqueid": {"tmdb": "42"},
                    "playcount": 2,
                    "lastplayed": "2020-01-02 10:00:00",
                    "resume": {"position": 731 if index == 0 else 0, "total": 2400},
                }
            )
        rpc = EditWatermarkRpc(rows, indexed=indexed)
        catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )
        controller = self.media.MediaController(
            catalog, self.media.MediaServices(rpc, None, list, lambda: True, Mock())
        )
        if not indexed:
            catalog.add_local(files, "movies")
            controller.import_file_history([rows[1]])
        controller.import_library(restore=False)
        key = catalog.find_path(files[1])
        self.assertEqual(key, catalog.find_path(files[0]))
        self.assertEqual(catalog.state["items"][key]["progress"]["position"], 731)
        return controller, rpc, key

    def _final_timestamp_after_explicit_edit(self, *, indexed: bool) -> None:
        controller, rpc, key = self._edit_watermark_catalogue(indexed=indexed)
        catalog = controller.catalog
        item = catalog.state["items"][key]
        controller.capture()
        self.assertFalse(controller.active["clock_confirmed"])
        self.assertEqual(controller.active["playcount"], 2)
        self.assertEqual(rpc.final_reads, 0)
        edit_time = self.media._played_at("2020-01-03 10:00:02")
        rpc.rows[0]["playcount"] = 0
        with patch.object(self.media.time, "time", return_value=edit_time):
            controller.import_library(restore=False)
        self.assertEqual(item["native_edit_at"], edit_time)
        self.assertEqual(item["progress"]["position"], 731)
        self.assertEqual(item["progress"]["playcount"], 0)
        self.assertLess(item["progress"]["lastplayed"], edit_time)
        rpc.final_details["lastplayed"] = "2020-01-03 10:00:00"
        self.assertGreater(
            self.media._played_at(rpc.final_details["lastplayed"]),
            item["progress"]["lastplayed"],
        )
        before = copy.deepcopy(item)
        durable_before = catalog.path.read_bytes()
        rpc.playing = False
        controller.capture()
        self.assertEqual(rpc.final_reads, 1)
        self.assertIsNone(controller.active)
        self.assertEqual(item, before)
        self.assertEqual(catalog.path.read_bytes(), durable_before)
        catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )
        self.assertEqual(catalog.state["items"][key], before)
        rpc.index_rows()
        restored = self.media.MediaController(
            catalog, self.media.MediaServices(rpc, None, list, lambda: True, Mock())
        )
        restored.import_library(restore=True)
        self.assertEqual(catalog.state["items"][key]["progress"], before["progress"])
        self.assertEqual(catalog.state["items"][key]["native_edit_at"], edit_time)
        self.assertTrue(rpc.writes)
        self.assertTrue(
            all(
                values["resume"]["position"] == 731 and values["playcount"] == 0
                for _method, values in rpc.writes
            )
        )

    def test_indexed_final_timestamp_cannot_undo_newer_explicit_edit(self) -> None:
        self._final_timestamp_after_explicit_edit(indexed=True)

    def test_unindexed_final_timestamp_cannot_undo_newer_explicit_edit(self) -> None:
        self._final_timestamp_after_explicit_edit(indexed=False)


if __name__ == "__main__":
    unittest.main()
