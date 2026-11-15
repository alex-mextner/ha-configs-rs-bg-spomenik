"""Keep authoritative catalogue resume positions through real bridge playback."""

# Preserve nonpackage discovery and real unittest assertions.
# ruff: noqa: PT009, INP001
from __future__ import annotations

import copy
import importlib.util
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
FIRST = "a" * 40
SECOND = "b" * 40
ZERO_TIME = {"hours": 0, "minutes": 0, "seconds": 0, "milliseconds": 0}


class ResumeResetPlaybackTests(unittest.TestCase):
    """A native bookmark from another encode cannot override a saved reset."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "host_explicit_resume", ROOT / "scripts/host/ha-host-actions.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture_bridge_unavailable"
            raise ImportError(message)
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-explicit-resume-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.download = self.root / "downloads"
        self.download.mkdir()
        media = self.host._media_module
        self.catalog = media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )
        self.torrents = [self._torrent(FIRST, 7), self._torrent(SECOND, 8)]
        self.catalog.ingest(copy.deepcopy(self.torrents), now=200)
        self.assertEqual(len(self.catalog.state["items"]), 1)
        self.item = next(iter(self.catalog.state["items"].values()))
        self.native_rows = [
            self._native_row(FIRST, 101, playcount=1, position=0),
            self._native_row(SECOND, 102, playcount=0, position=731),
        ]
        self.opens: list[dict[str, Any]] = []
        self.playing_file = ""
        self.playing_position = -1.0
        self.controller = self._new_controller()
        self.controller.import_library()
        self.assertEqual(self.item["progress"]["playcount"], 1)
        self.assertEqual(self.item["progress"]["position"], 731)

    def _new_controller(self) -> Any:
        media = self.host._media_module
        return media.MediaController(
            self.catalog,
            media.MediaServices(
                self._native_rpc,
                None,
                lambda: copy.deepcopy(self.torrents),
                lambda: True,
                lambda *_args, **_kwargs: None,
            ),
        )

    def _prepare_unobserved_bookmark(self) -> None:
        self.catalog = self.host._media_module.MediaCatalog(
            self.root / "fresh-state",
            self.root / "fresh-library",
            self.root / "archive",
            minimum_size=1,
        )
        self.catalog.ingest(copy.deepcopy(self.torrents), now=200)
        self.assertEqual(len(self.catalog.state["items"]), 1)
        self.item = next(iter(self.catalog.state["items"].values()))
        self.native_rows = [
            self._native_row(FIRST, 101, playcount=0, position=0),
            self._native_row(SECOND, 102, playcount=0, position=420),
        ]
        self.controller = self._new_controller()
        self.assertEqual(self.item["progress"], {})

    def _torrent(self, digest: str, native_id: int) -> dict[str, Any]:
        path = self.download / f"Shared.Movie.{native_id}.mkv"
        path.write_bytes(b"completed fixture video")
        path.with_suffix(".nfo").write_text(
            "<movie><title>Shared Movie</title><year>2020</year>"
            '<uniqueid type="tmdb" default="true">42</uniqueid></movie>'
        )
        size = path.stat().st_size
        self.catalog.register_source({"hash": digest, "media_type": "movies"})
        return {
            "id": native_id,
            "hashString": digest,
            "name": path.name,
            "downloadDir": str(self.download),
            "doneDate": 100 + native_id,
            "files": [{"name": path.name, "length": size, "bytesCompleted": size}],
            "fileStats": [{"wanted": True, "bytesCompleted": size}],
            "status": 6,
        }

    def _native_row(
        self, digest: str, native_id: int, *, playcount: int, position: float
    ) -> dict[str, Any]:
        asset = self.item["assets"][digest + ":0"]
        return {
            "movieid": native_id,
            "file": asset["library_path"],
            "title": "Shared Movie",
            "year": 2020,
            "uniqueid": {"tmdb": "42"},
            "playcount": playcount,
            "lastplayed": "",
            "resume": {"position": position, "total": 1800},
        }

    def _native_rpc(self, method: str, arguments: dict[str, Any]) -> Any:
        collections = {
            "VideoLibrary.GetTVShows": ("tvshows", []),
            "VideoLibrary.GetMovies": ("movies", self.native_rows),
            "VideoLibrary.GetEpisodes": ("episodes", []),
        }
        if method in collections:
            key, rows = collections[method]
            return {key: copy.deepcopy(rows), "limits": {"total": len(rows)}}
        if method == "Player.Open":
            self._open_native(arguments)
            return "OK"
        if method == "Player.GetActivePlayers":
            return [{"type": "video", "playerid": 1}]
        if method == "Player.GetItem":
            return {"item": {"file": self.playing_file}}
        return self.fail(f"Unexpected native call: {method}")

    def _open_native(self, arguments: dict[str, Any]) -> None:
        self.opens.append(copy.deepcopy(arguments))
        self.playing_file = arguments["item"]["file"]
        option = arguments["options"]["resume"]
        if option is True:
            native = next(
                row for row in self.native_rows if row["file"] == self.playing_file
            )
            self.playing_position = native["resume"]["position"]
            return
        self.assertIsInstance(option, dict)
        self.playing_position = (
            option["hours"] * 3600
            + option["minutes"] * 60
            + option["seconds"]
            + option["milliseconds"] / 1000
        )

    def _reset_first_encode(self) -> None:
        self.native_rows[0]["playcount"] = 0
        self.native_rows[0]["resume"]["position"] = 0
        self.controller.import_library()
        self.assertEqual(self.item["progress"]["playcount"], 0)
        self.assertEqual(self.item["progress"]["position"], 0)
        self.assertEqual(self.native_rows[1]["resume"]["position"], 731)

    def _play_second_encode(self, *, manual: bool = False) -> bool | dict[str, Any]:
        selected = self.catalog.select_exact(
            self.item["content_key"], SECOND, SECOND + ":0"
        )
        payload = {
            name: selected[name] for name in ("content_key", "torrent_hash", "asset_id")
        }
        payload["expected_power_intent_revision"] = "fixture"
        with (
            patch.object(self.host, "_media_controller", return_value=self.controller),
            patch.object(self.host, "KODI_MEDIA_ENABLED", new=True),
            patch.object(
                self.host,
                "_new_power_guard",
                return_value=Mock(expected_revision="fixture"),
            ),
            patch.object(self.host, "ensure_kodi_library_setup", return_value={}),
            patch.object(
                self.host, "start_kodi", return_value={"kodi": "already_running"}
            ),
            patch.object(self.host, "wait_for_kodi_jsonrpc", return_value={}),
            patch.object(self.host, "_media_rpc", side_effect=self._native_rpc),
        ):
            if manual:
                result = self.host.kodi_play_path(
                    {
                        "path": self.item["assets"][SECOND + ":0"]["source_path"],
                        "torrent_hash": SECOND,
                        "media_type": "movies",
                    }
                )
            else:
                result = self.host.kodi_media_play(payload)
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(result["selection"]["asset_id"], SECOND + ":0")
        self.assertEqual(len(self.opens), 1)
        return self.opens[0]["options"]["resume"]

    def test_absent_progress_uses_native_bookmark_for_exact_play(self) -> None:
        self._prepare_unobserved_bookmark()
        option = self._play_second_encode()
        self.assertIs(option, expr2=True)
        self.assertEqual(self.playing_position, 420)
        self.assertEqual(self.item["progress"], {})

    def test_absent_progress_uses_native_bookmark_for_manual_play(self) -> None:
        self._prepare_unobserved_bookmark()
        option = self._play_second_encode(manual=True)
        self.assertIs(option, expr2=True)
        self.assertEqual(self.playing_position, 420)
        self.assertEqual(self.item["progress"], {})

    def test_cross_encode_watched_reset_opens_at_explicit_zero(self) -> None:
        self._reset_first_encode()
        option = self._play_second_encode()
        self.assertEqual(option, ZERO_TIME)
        self.assertEqual(self.playing_position, 0)
        self.assertEqual(self.native_rows[1]["resume"]["position"], 731)
        self.assertEqual(self.item["progress"]["position"], 0)

    def test_new_progress_after_reset_keeps_fractional_timestamp(self) -> None:
        self._reset_first_encode()
        self.native_rows[0]["resume"]["position"] = 95.125
        self.controller.import_library()
        self.assertEqual(self.item["progress"]["position"], 95.125)
        option = self._play_second_encode()
        self.assertEqual(
            option, {"hours": 0, "minutes": 1, "seconds": 35, "milliseconds": 125}
        )
        self.assertEqual(self.playing_position, 95.125)


if __name__ == "__main__":
    unittest.main()
