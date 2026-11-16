"""Deletion, resume and bounded download behavior, with no live services."""

# Preserve nonpackage pytest/unittest discovery and real unittest assertions.
# ruff: noqa: PT009, PT027, INP001
import hashlib
import importlib.util
import json
import multiprocessing
import runpy
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

JsonObject = dict[str, Any]
RPC = Callable[[str, JsonObject], Any]

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "scripts/host/ha_kodi_media.py"
FIXTURE_EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"


class KodiMediaTests(unittest.TestCase):
    """Exercise durable media state against isolated native/RPC fixtures."""

    @classmethod
    def setUpClass(cls) -> None:
        if not (MODULE.is_file()):
            message = "fixture_module_unavailable"
            raise ImportError(message)
        spec = importlib.util.spec_from_file_location("ha_kodi_media_test", MODULE)
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ha-kodi-media-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.download = self.base / "downloads"
        self.download.mkdir()
        self.archive = self.base / "transmission"
        self.archive.mkdir()
        capacity = patch.object(
            self.media._torrent_module.shutil,
            "disk_usage",
            return_value=SimpleNamespace(total=2 * 1024**4, used=1024**4, free=1024**4),
        )
        self.addCleanup(capacity.stop)
        capacity.start()
        self.catalog = self.media.MediaCatalog(
            self.base / "state", self.base / "library", self.archive, minimum_size=1
        )

    def torrent(
        self,
        name: str = "Example.Show.S01.1080p",
        episodes: int = 12,
        completed: int = 3,
        digest: str = "a" * 40,
        *,
        native_id: int = 7,
    ) -> Any:
        files, stats = [], []
        for number in range(1, episodes + 1):
            relative = f"{name}/Example.Show.S01E{number:02d}.mkv"
            length = 1024
            done = length if number <= completed else 0
            if done:
                path = self.download / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x" * length)
            files.append({"name": relative, "length": length, "bytesCompleted": done})
            stats.append({"bytesCompleted": done, "wanted": True})
        torrent = {
            "id": native_id,
            "_daemon_epoch": FIXTURE_EPOCH,
            "_rpc_session": "fixture-session",
            "hashString": digest,
            "name": name,
            "downloadDir": str(self.download),
            "files": files,
            "fileStats": stats,
            "status": 4,
            "addedDate": 10,
            "doneDate": 0,
            "labels": [],
        }
        if digest not in self.catalog.state["sources"]:
            self.catalog.register_source(
                {
                    "hash": digest,
                    "managed_queue": True,
                    "creation_instance": self.creation(torrent),
                }
            )
        return torrent

    @staticmethod
    def creation(torrent: JsonObject) -> JsonObject:
        """Return the immutable witness attached to this synthetic original add."""
        return {"id": torrent["id"], "daemon_epoch": torrent["_daemon_epoch"]}

    def register_created(self, torrent: JsonObject, *, start: bool) -> None:
        """Attach setup intent to the original native instance in this fixture."""
        self.catalog.register_source(
            {
                "hash": torrent["hashString"],
                "managed_queue": True,
                "start_after_setup": start,
                "creation_instance": self.creation(torrent),
            }
        )

    def test_progress_and_torrent_archive_survive_download_and_daemon_removal(
        self,
    ) -> None:
        digest = hashlib.sha1(b"d4:name4:teste", usedforsecurity=False).hexdigest()
        torrent = self.torrent(digest=digest)
        source = self.archive / (digest + ".torrent")
        source.write_bytes(b"d4:infod4:name4:testee")
        torrent["torrentFile"] = str(source)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("series")
        self.catalog.progress(
            selected["content_key"], position=731, total=2400, playcount=0, now=110
        )
        Path(selected["source_path"]).unlink()
        source.unlink()
        self.catalog.ingest([], now=120)
        restored = self.media.MediaCatalog(
            self.base / "state", self.base / "library", self.archive, minimum_size=1
        )
        item = restored.state["items"][selected["content_key"]]
        self.assertEqual(item["progress"]["position"], 731)
        self.assertTrue(
            (self.base / "state/torrents" / (digest + ".torrent")).is_file()
        )
        self.assertEqual(restored.select("series")["episode"], 2)

    def test_series_resumes_then_advances_and_prefers_last_watched_show(self) -> None:
        first = self.torrent(episodes=4, completed=4)
        self.catalog.ingest([first], now=100)
        selected = self.catalog.select("series")
        self.catalog.progress(
            selected["content_key"], position=300, total=2400, now=120
        )
        other = self.torrent(name="Other.Show.S01.1080p", digest="b" * 40)
        self.catalog.ingest([first, other], now=200)
        self.assertEqual(
            self.catalog.select("series")["content_key"], selected["content_key"]
        )
        self.catalog.progress(
            selected["content_key"], position=0, total=2400, playcount=1, now=220
        )
        self.assertEqual(self.catalog.select("series")["episode"], 2)

    def test_newest_completed_movie_is_not_newest_added_incomplete_movie(self) -> None:
        older = self.torrent(name="Older.Movie.2020.1080p", episodes=0, digest="c" * 40)
        newer = self.torrent(name="Newer.Movie.2021.1080p", episodes=0, digest="d" * 40)
        for torrent, done in ((older, 1024), (newer, 0)):
            file = torrent["name"] + ".mkv"
            torrent["files"] = [{"name": file, "length": 1024, "bytesCompleted": done}]
            torrent["fileStats"] = [{"wanted": True, "bytesCompleted": done}]
            if done:
                (self.download / file).write_bytes(b"x" * 1024)
        self.catalog.ingest([older, newer], now=100)
        self.assertEqual(self.catalog.select("movies")["torrent_hash"], "c" * 40)
        (self.download / newer["files"][0]["name"]).write_bytes(b"x" * 1024)
        newer["fileStats"][0]["bytesCompleted"] = 1024
        self.catalog.ingest([older, newer], now=200)
        self.assertEqual(self.catalog.select("movies")["torrent_hash"], "d" * 40)

    def test_new_encode_of_same_episode_retains_history(self) -> None:
        first = self.torrent(episodes=1, completed=1)
        self.catalog.ingest([first], now=100)
        selected = self.catalog.select("series")
        self.catalog.progress(
            selected["content_key"], position=731, total=2400, now=110
        )
        alternate = self.torrent(
            name="Example.Show.S01.720p", episodes=1, completed=1, digest="b" * 40
        )
        self.catalog.ingest([alternate], now=200)
        self.assertEqual(
            self.catalog.select("series")["content_key"], selected["content_key"]
        )
        self.assertEqual(self.catalog.select("series")["resume"]["position"], 731)

    def test_initial_batch_limits_to_ten_and_refill_does_not_duplicate_pending(
        self,
    ) -> None:
        torrent = self.torrent(episodes=24, completed=0)
        self.catalog.ingest([torrent], now=100)
        plan = self.catalog.queue_plan(torrent, free_bytes=10**9)
        self.assertEqual(plan["files_wanted"], list(range(10)))
        self.assertEqual(plan["files_unwanted"], list(range(10, 24)))
        self.catalog.queue_applied(torrent["hashString"], plan)
        for index, stat in enumerate(torrent["fileStats"]):
            stat["wanted"] = index < 10
        self.assertEqual(
            self.catalog.queue_plan(torrent, free_bytes=10**9)["status"], "pending"
        )

    def test_queue_refills_ten_after_nine_watched_and_one_remaining(self) -> None:
        torrent = self.torrent(episodes=24, completed=10)
        self.catalog.ingest([torrent], now=100)
        plan = self.catalog.queue_plan(torrent, free_bytes=10**9)
        self.catalog.queue_applied(torrent["hashString"], plan)
        for index, stat in enumerate(torrent["fileStats"]):
            stat["wanted"] = index < 10
        for _ in range(9):
            selected = self.catalog.select("series")
            self.catalog.progress(
                selected["content_key"], position=0, total=2400, playcount=1, now=110
            )
        plan = self.catalog.queue_plan(torrent, free_bytes=10**9)
        self.assertEqual(plan["files_wanted"], list(range(10, 20)))

    def test_queue_refuses_paused_low_disk_and_uncertain_episode_names(self) -> None:
        torrent = self.torrent(completed=0)
        self.catalog.ingest([torrent], now=100)
        self.assertEqual(
            self.catalog.queue_plan(torrent, free_bytes=0)["status"], "low_disk"
        )
        self.catalog.queue_applied(
            torrent["hashString"], self.catalog.queue_plan(torrent, free_bytes=10**9)
        )
        torrent["status"] = 0
        self.assertEqual(
            self.catalog.queue_plan(torrent, free_bytes=10**9)["status"], "paused"
        )
        torrent["status"] = 4
        torrent["files"][0]["name"] = "Example.Show/unknown.mkv"
        self.assertEqual(
            self.catalog.queue_plan(torrent, free_bytes=10**9)["status"],
            "ambiguous_episodes",
        )

    def test_future_episode_is_not_queued(self) -> None:
        torrent = self.torrent(episodes=3, completed=0)
        self.catalog.ingest([torrent], now=100)
        item = next(
            item
            for item in self.catalog.state["items"].values()
            if item["episode"] == 3
        )
        item["aired"] = "2999-01-01"
        plan = self.catalog.queue_plan(torrent, free_bytes=10**9)
        self.assertNotIn(2, plan["files_wanted"])

    def test_nfo_exposes_origin_without_tracker_credentials(self) -> None:
        torrent = self.torrent(episodes=1, completed=1)
        self.catalog.register_source(
            {
                "hash": torrent["hashString"],
                "source_name": "RuTracker",
                "source_url": "https://rutracker.org/forum/viewtopic.php?t=123&passkey=private",
                "title": torrent["name"],
            }
        )
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("series")
        nfo = Path(selected["library_path"]).with_suffix(".nfo")
        text = nfo.read_text()
        self.assertIn("RuTracker", text)
        self.assertNotIn("private", text)
        self.assertIn(
            "viewtopic.php?t=123", self.media.parse_nfo(text.encode()).findtext("plot")
        )
        self.assertEqual(self.media.parse_nfo(text.encode()).findtext("episode"), "1")

    def test_nfo_parser_rejects_dtd_and_entity_declarations(self) -> None:
        samples = [
            b'<!DOCTYPE movie [<!ENTITY title "expanded">]><movie>&title;</movie>',
            b'<!DOCTYPE movie SYSTEM "https://example.invalid/fixture.dtd"><movie/>',
        ]
        for data in samples:
            with (
                self.subTest(data=data),
                self.assertRaisesRegex(ValueError, "nfo_declarations_forbidden"),
            ):
                self.media.parse_nfo(data)

    def test_corrupt_history_is_not_silently_replaced(self) -> None:
        self.catalog.ingest([self.torrent()], now=100)
        path = self.base / "state/catalog.json"
        path.write_text("{broken")
        with self.assertRaises(self.media.MediaError):
            self.media.MediaCatalog(
                self.base / "state", self.base / "library", self.archive, minimum_size=1
            )
        self.assertEqual(path.read_text(), "{broken")

    def test_torrent_path_escape_is_rejected(self) -> None:
        torrent = self.torrent(episodes=1, completed=1)
        torrent["files"][0]["name"] = "../outside.mkv"
        (self.base / "outside.mkv").write_bytes(b"x" * 1024)
        result = self.catalog.ingest([torrent], now=100)
        self.assertEqual(result["linked_count"], 0)
        self.assertEqual(self.catalog.state["items"], {})
        self.assertFalse(
            any(path.is_symlink() for path in (self.base / "library").rglob("*"))
        )
        with self.assertRaises(self.media.MediaError):
            self.catalog.select("auto")

    def test_manual_torrent_selections_are_preserved(self) -> None:
        torrent = self.torrent(completed=0)
        self.catalog.state["sources"][torrent["hashString"]]["managed_queue"] = False
        self.catalog.ingest([torrent], now=100)
        self.assertEqual(
            self.catalog.queue_plan(torrent, free_bytes=10**9)["status"], "unmanaged"
        )

    def test_unavailable_metadata_is_reported_without_starting(self) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        self.catalog.ingest([torrent], now=100)
        self.assertEqual(
            self.catalog.queue_plan(torrent, free_bytes=10**9)["status"],
            "awaiting_metadata",
        )

    def test_controller_never_sends_empty_file_selection_arrays(self) -> None:
        torrent = self.torrent(episodes=3, completed=0)
        calls = []
        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                lambda *_args, **_kwargs: {},
                lambda method, args: calls.append((method, args)),
                lambda: [torrent],
                lambda: False,
                lambda *_args, **_kwargs: None,
            ),
        )
        controller.refresh(scan=False)
        change = next(args for method, args in calls if method == "torrent-set")
        self.assertEqual(change["files-wanted"], [0, 1, 2])
        self.assertNotIn("files-unwanted", change)

    def test_imports_existing_kodi_progress_for_deleted_media(self) -> None:
        native = {
            "movieid": 12,
            "title": "Old Movie",
            "file": "/missing/Old.mkv",
            "playcount": 0,
            "lastplayed": "2026-10-01 10:20:30",
            "resume": {"position": 925, "total": 6000},
            "uniqueid": {"imdb": "tt1234567"},
        }

        def rpc(method: str, _params: JsonObject = None) -> Any:
            if method == "VideoLibrary.GetMovies":
                return {"movies": [native], "limits": {"total": 1}}
            if method == "VideoLibrary.GetEpisodes":
                return {"episodes": [], "limits": {"total": 0}}
            if method == "VideoLibrary.GetTVShows":
                return {"tvshows": [], "limits": {"total": 0}}
            raise AssertionError(method)

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc,
                lambda *_args: None,
                list,
                lambda: True,
                lambda *_args, **_kwargs: None,
            ),
        )
        result = controller.import_library(restore=False)
        self.assertEqual(result["movies"], 1)
        self.assertEqual(result["resume"], 1)
        item = self.catalog.state["items"]["movie:imdb:tt1234567"]
        self.assertEqual(item["progress"]["position"], 925)
        self.assertFalse(self.catalog._available(item))

    def test_periodic_and_final_native_position_are_saved_without_completion_inference(
        self,
    ) -> None:
        torrent = self.torrent(episodes=1, completed=1)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("series")
        active = [True]

        def rpc(method: str, _params: JsonObject = None) -> Any:
            if method == "Player.GetActivePlayers":
                return [{"playerid": 1, "type": "video"}] if active[0] else []
            if method == "Player.GetItem":
                return {"item": {"file": selected["library_path"]}}
            if method == "Player.GetProperties":
                return {
                    "time": {"minutes": 12, "seconds": 1},
                    "totaltime": {"minutes": 40},
                    "speed": 1,
                }
            if method == "Files.GetFileDetails":
                return {
                    "filedetails": {
                        "playcount": 0,
                        "resume": {"position": 729, "total": 2400},
                    }
                }
            raise AssertionError(method)

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc,
                lambda *_args: None,
                lambda: [torrent],
                lambda: True,
                lambda *_args, **_kwargs: None,
            ),
        )
        controller.capture()
        self.assertEqual(
            self.catalog.state["items"][selected["content_key"]]["progress"][
                "position"
            ],
            721,
        )
        active[0] = False
        controller.capture()
        progress = self.catalog.state["items"][selected["content_key"]]["progress"]
        self.assertEqual(progress["position"], 729)
        self.assertEqual(progress["playcount"], 0)

    def test_managed_new_series_starts_only_after_selection_succeeds(self) -> None:
        torrent = self.torrent(episodes=3, completed=0)
        torrent["status"] = 0
        self.register_created(torrent, start=True)
        calls = []
        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                lambda *_args, **_kwargs: {},
                lambda method, args: calls.append((method, args)),
                lambda: [torrent],
                lambda: False,
                lambda *_args, **_kwargs: None,
            ),
        )
        controller.refresh(scan=False)
        self.assertEqual(
            [method for method, _ in calls], ["torrent-set", "torrent-start"]
        )

    def test_malformed_torrent_is_not_archived_as_valid_metainfo(self) -> None:
        info = b"d4:name4:teste"
        digest = hashlib.sha1(info, usedforsecurity=False).hexdigest()
        valid = b"d4:info" + info + b"e"
        self.assertTrue(self.media._metainfo_matches(valid, digest))
        torrent = self.torrent(digest=digest)
        source = self.archive / (digest + ".torrent")
        source.write_bytes(valid + b"trailing-junk")
        torrent["torrentFile"] = str(source)
        self.catalog.ingest([torrent], now=100)
        self.assertFalse(
            (self.base / "state/torrents" / (digest + ".torrent")).exists()
        )

    def test_truncated_replacement_file_is_not_selected(self) -> None:
        torrent = self.torrent(episodes=1, completed=1)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("series")
        Path(selected["source_path"]).write_bytes(b"partial")
        self.catalog.ingest([], now=120)
        with self.assertRaises(self.media.MediaError):
            self.catalog.select("series")

    def test_rewatch_resume_is_preserved_with_existing_playcount(self) -> None:
        self.catalog.ingest([self.torrent(episodes=1, completed=1)], now=100)
        selected = self.catalog.select("series")
        self.catalog.progress(
            selected["content_key"], position=120, total=2400, playcount=1, now=120
        )
        self.assertEqual(self.catalog.select("series")["resume"]["position"], 120)

    def test_archive_failure_does_not_leave_success_looking_partial_file(self) -> None:

        digest = hashlib.sha1(b"d4:name4:teste", usedforsecurity=False).hexdigest()
        torrent = self.torrent(digest=digest)
        source = self.archive / (digest + ".torrent")
        source.write_bytes(b"d4:infod4:name4:testee")
        torrent["torrentFile"] = str(source)
        with patch.object(
            self.media.os, "fsync", side_effect=OSError("fixture disk failure")
        ):
            self.assertEqual(self.catalog._archive(torrent, digest), "")
        self.assertFalse(
            (self.base / "state/torrents" / (digest + ".torrent")).exists()
        )
        self.assertTrue(self.catalog._archive(torrent, digest))

    def test_same_title_remakes_keep_separate_history(self) -> None:
        for year, digest in ((1960, "c" * 40), (2020, "d" * 40)):
            file = self.download / f"Film.{year}.mkv"
            file.write_bytes(b"x" * 1024)
            file.with_suffix(".nfo").write_text(
                f"<movie><title>Same Title</title><year>{year}</year></movie>"
            )
            torrent = {
                "hashString": digest,
                "name": f"Film.{year}",
                "downloadDir": str(self.download),
                "files": [{"name": file.name, "length": 1024, "bytesCompleted": 1024}],
                "fileStats": [{"wanted": True, "bytesCompleted": 1024}],
            }
            self.catalog.ingest([torrent], now=year)
        self.assertEqual(len(self.catalog.state["items"]), 2)

    def test_file_stats_may_be_absent_during_metadata_refresh(self) -> None:
        torrent = self.torrent(completed=0)
        torrent["fileStats"] = []
        self.catalog.ingest([torrent], now=100)
        plan = self.catalog.queue_plan(torrent, free_bytes=10**9)
        self.assertEqual(plan["files_wanted"], list(range(10)))

    def test_scan_revision_changes_for_new_file_but_not_progress(self) -> None:
        torrent = self.torrent(episodes=2, completed=1)
        self.catalog.ingest([torrent], now=100)
        revision = self.catalog.state["scan_revision"]
        first = self.catalog.select("series")
        self.catalog.progress(first["content_key"], position=60, total=2400, now=110)
        self.catalog.ingest([torrent], now=120)
        self.assertEqual(self.catalog.state["scan_revision"], revision)
        second = self.download / torrent["files"][1]["name"]
        second.write_bytes(b"x" * 1024)
        torrent["fileStats"][1]["bytesCompleted"] = 1024
        self.catalog.ingest([torrent], now=130)
        self.assertGreater(self.catalog.state["scan_revision"], revision)

    def test_direct_episode_transition_finalizes_previous_native_watched_state(
        self,
    ) -> None:
        torrent = self.torrent(episodes=2, completed=2)
        self.catalog.ingest([torrent], now=100)
        first = self.catalog.select("series")
        second = next(
            row for row in self.catalog.state["items"].values() if row["episode"] == 2
        )
        second_path = next(iter(second["assets"].values()))["library_path"]
        current = [first["library_path"]]

        def rpc(method: str, params: JsonObject = None) -> Any:
            if method == "Player.GetActivePlayers":
                return [{"playerid": 1, "type": "video"}]
            if method == "Player.GetItem":
                return {"item": {"file": current[0]}}
            if method == "Player.GetProperties":
                return {
                    "time": {"seconds": 10},
                    "totaltime": {"minutes": 40},
                    "speed": 1,
                }
            if method == "Files.GetFileDetails":
                self.assertEqual(params["file"], first["library_path"])
                return {
                    "filedetails": {
                        "playcount": 1,
                        "resume": {"position": 0, "total": 2400},
                    }
                }
            raise AssertionError(method)

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc,
                lambda *_args: None,
                list,
                lambda: True,
                lambda *_args, **_kwargs: None,
            ),
        )
        controller.capture()
        current[0] = second_path
        controller.capture()
        self.assertEqual(
            self.catalog.state["items"][first["content_key"]]["progress"]["playcount"],
            1,
        )

    def test_new_managed_magnet_fetches_metadata_under_temporary_limit_then_selects(
        self,
    ) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        torrent.update(status=0, downloadLimit=77, downloadLimited=False)
        self.register_created(torrent, start=True)
        calls = []
        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                lambda *_args: {},
                lambda method, args: calls.append((method, args)),
                lambda: [torrent],
                lambda: False,
                lambda *_args, **_kwargs: None,
            ),
        )
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "metadata_pending")
        self.assertEqual(
            calls,
            [
                (
                    "torrent-set",
                    {"ids": [7], "downloadLimit": 1, "downloadLimited": True},
                ),
                ("torrent-start", {"ids": [7]}),
            ],
        )
        metadata = self.torrent(episodes=12, completed=0)
        torrent.update(metadata, status=4, downloadLimit=1, downloadLimited=True)
        calls.clear()
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "queued")
        self.assertEqual(calls[0], ("torrent-stop", {"ids": [7]}))
        self.assertIn(
            (
                "torrent-set",
                {"ids": [7], "downloadLimit": 77, "downloadLimited": False},
            ),
            calls,
        )
        selection = next(
            args
            for method, args in calls
            if method == "torrent-set" and "files-wanted" in args
        )
        self.assertEqual(selection["files-wanted"], list(range(10)))
        self.assertEqual(calls[-1], ("torrent-start", {"ids": [7]}))

    def test_metadata_timeout_pauses_and_restores_exact_prior_limits(self) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        torrent.update(status=0, downloadLimit=25, downloadLimited=True)
        self.register_created(torrent, start=True)
        calls = []
        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                lambda *_args: {},
                lambda method, args: calls.append((method, args)),
                lambda: [torrent],
                lambda: False,
                lambda *_args, **_kwargs: None,
            ),
        )
        controller.refresh(scan=False)
        record = self.catalog.state["torrents"][torrent["hashString"]]
        record["metadata_fetch"]["deadline"] = 0
        torrent.update(status=4, downloadLimit=1, downloadLimited=True)
        calls.clear()
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "metadata_timeout")
        self.assertEqual(
            calls,
            [
                ("torrent-stop", {"ids": [7]}),
                (
                    "torrent-set",
                    {"ids": [7], "downloadLimit": 25, "downloadLimited": True},
                ),
            ],
        )

    def test_managed_initial_batch_excludes_large_nonvideo_extras(self) -> None:
        torrent = self.torrent(episodes=12, completed=0)
        torrent["files"].append(
            {"name": "bonus.iso", "length": 10**12, "bytesCompleted": 0}
        )
        torrent["fileStats"].append({"wanted": True, "bytesCompleted": 0})
        self.catalog.ingest([torrent], now=100)
        plan = self.catalog.queue_plan(torrent, free_bytes=10**9)
        self.assertEqual(plan["files_wanted"], list(range(10)))
        self.assertIn(12, plan["files_unwanted"])

    def test_native_provider_history_restores_unique_normalized_episode(self) -> None:
        item = {
            "episodeid": 1,
            "title": "Pilot",
            "file": "/gone/show-s01e01.mkv",
            "showtitle": "Example Show",
            "tvshowid": 2,
            "season": 1,
            "episode": 1,
            "uniqueid": {"tvdb": "101"},
            "resume": {"position": 731, "total": 2400},
            "playcount": 0,
            "lastplayed": "2026-01-01 12:00:00",
        }

        def rpc(method: str, _params: JsonObject) -> Any:
            key = {
                "VideoLibrary.GetTVShows": "tvshows",
                "VideoLibrary.GetMovies": "movies",
                "VideoLibrary.GetEpisodes": "episodes",
            }[method]
            values = {
                "tvshows": [
                    {"tvshowid": 2, "title": "Example Show", "uniqueid": {"tvdb": "10"}}
                ],
                "movies": [],
                "episodes": [item],
            }
            return {key: values[key], "limits": {"total": len(values[key])}}

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc,
                lambda *_args: None,
                list,
                lambda: True,
                lambda *_args, **_kwargs: None,
            ),
        )
        controller.import_library()
        torrent = self.torrent(episodes=2, completed=2)
        self.catalog.ingest([torrent], now=100)
        self.catalog.ingest([torrent], now=120)
        selected = self.catalog.select("series")
        self.assertEqual(selected["resume"]["position"], 731)
        self.assertEqual(selected["content_key"], "episode:tvdb:101")
        self.assertEqual(
            {row["show_key"] for row in self.catalog.state["items"].values()},
            {"tvdb:10"},
        )

    def test_conflicting_provider_ids_do_not_merge_same_named_episodes(self) -> None:
        for provider_id, digest in (("101", "a" * 40), ("202", "b" * 40)):
            torrent = self.torrent(
                name=f"Example.Show.S01.{provider_id}.1080p",
                episodes=1,
                completed=1,
                digest=digest,
            )
            file = self.download / torrent["files"][0]["name"]
            file.with_suffix(".nfo").write_text(
                f"<episodedetails><title>Pilot</title><season>1</season><episode>1</episode>"
                f'<uniqueid type="tvdb">{provider_id}</uniqueid></episodedetails>'
            )
            self.catalog.ingest([torrent], now=100)
        self.assertEqual(len(self.catalog.state["items"]), 2)

    def test_close_restores_inflight_metadata_limit_and_pauses(self) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        torrent.update(status=0, downloadLimit=77, downloadLimited=False)
        self.register_created(torrent, start=True)
        calls = []
        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                lambda *_args: {},
                lambda method, args: calls.append((method, args)),
                lambda: [torrent],
                lambda: False,
                lambda *_args, **_kwargs: None,
            ),
        )
        controller.refresh(scan=False)
        calls.clear()
        controller.close()
        self.assertEqual(
            calls,
            [
                ("torrent-stop", {"ids": [7]}),
                (
                    "torrent-set",
                    {"ids": [7], "downloadLimit": 77, "downloadLimited": False},
                ),
            ],
        )

    def test_kodi_rpc_failure_does_not_hide_metadata_queue_result(self) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        torrent.update(status=0, downloadLimit=77, downloadLimited=False)
        self.register_created(torrent, start=True)

        def rpc(*_args: Any) -> None:
            message = "kodi_unavailable"
            raise self.media.MediaError(message)

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc,
                lambda *_args: None,
                lambda: [torrent],
                lambda: True,
                lambda *_args, **_kwargs: None,
            ),
        )
        result = controller.refresh()
        self.assertEqual(result["queue"][0]["status"], "metadata_pending")
        self.assertEqual(result["indexing"], "kodi_unavailable")

    def test_latest_watched_show_with_pending_next_episode_does_not_switch_show(
        self,
    ) -> None:
        first = self.torrent(episodes=2, completed=1)
        second = self.torrent(
            name="Other.Show.S01.1080p", episodes=2, completed=2, digest="b" * 40
        )
        self.catalog.ingest([first, second], now=100)
        watched = next(
            row
            for row in self.catalog.state["items"].values()
            if row["show_title"] == "Example Show" and row["episode"] == 1
        )
        self.catalog.progress(
            watched["content_key"], position=0, total=2400, playcount=1, now=200
        )
        with self.assertRaisesRegex(
            self.media.MediaError, "next_episode_not_downloaded"
        ):
            self.catalog.select("series")

    def test_initialized_pending_batch_pauses_before_space_exhaustion(self) -> None:
        torrent = self.torrent(episodes=12, completed=0)
        self.catalog.ingest([torrent], now=100)
        plan = self.catalog.queue_plan(torrent, free_bytes=10**9)
        self.catalog.queue_applied(torrent["hashString"], plan)
        for index, stat in enumerate(torrent["fileStats"]):
            stat["wanted"] = index < 10
        self.assertEqual(
            self.catalog.queue_plan(torrent, free_bytes=0)["status"], "low_disk"
        )

    def test_emergency_disk_pause_precedes_catalogue_write_failure(self) -> None:

        torrent = self.torrent(episodes=12, completed=0)
        self.catalog.ingest([torrent], now=100)
        plan = self.catalog.queue_plan(torrent, free_bytes=10**9)
        self.catalog.queue_applied(torrent["hashString"], plan)
        calls = []
        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                lambda *_args: {},
                lambda method, args: calls.append((method, args)),
                lambda: [torrent],
                lambda: False,
                lambda *_args, **_kwargs: None,
            ),
        )
        with (
            patch.object(
                self.catalog, "ingest", side_effect=OSError(28, "fixture full disk")
            ),
            patch.object(
                self.media._torrent_module.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=0),
            ),
        ):
            result = controller.refresh(scan=False)
        self.assertIn(("torrent-stop", {"ids": [7]}), calls)
        self.assertEqual(result["catalogue"], "unavailable")

    def metadata_timeout_fixture(self) -> tuple[JsonObject, JsonObject]:
        """Persist the original bounded metadata receipt before injecting failures."""
        torrent = self.torrent(episodes=0, completed=0)
        torrent.update(status=4, downloadLimit=1, downloadLimited=True)
        self.catalog.ingest([torrent], now=100)
        record = self.catalog.state["torrents"]["a" * 40]
        record["metadata_fetch"] = {
            "phase": "fetching",
            "deadline": 0,
            "download_limit": 77,
            "download_limited": False,
        }
        self.catalog.save()
        return torrent, record

    def test_metadata_timeout_cleanup_precedes_catalogue_write_failure(self) -> None:
        torrent, record = self.metadata_timeout_fixture()
        calls = []

        def rpc(method: str, arguments: JsonObject) -> None:
            if method == "torrent-set":
                durable = json.loads(self.catalog.path.read_text())
                fetch = durable["torrents"]["a" * 40]["metadata_fetch"]
                self.assertTrue(fetch["restore_started"])
                self.assertEqual(fetch["phase"], "fetching")
            calls.append((method, arguments))

        controller = self.controller_for(torrent, rpc)
        with patch.object(
            self.catalog, "ingest", side_effect=OSError(28, "fixture full disk")
        ):
            result = controller.refresh(scan=False)
        self.assertEqual(
            calls,
            [
                ("torrent-stop", {"ids": [7]}),
                (
                    "torrent-set",
                    {"ids": [7], "downloadLimit": 77, "downloadLimited": False},
                ),
            ],
        )
        self.assertEqual(record["metadata_fetch"]["phase"], "timeout")
        self.assertEqual(result["catalogue"], "unavailable")
        self.assertEqual(result["queue"][0]["status"], "metadata_timeout")

    def test_metadata_timeout_journal_failure_stops_without_restoring(self) -> None:
        torrent, record = self.metadata_timeout_fixture()
        durable_before = self.catalog.path.read_bytes()
        calls = []
        controller = self.controller_for(
            torrent, lambda method, arguments: calls.append((method, arguments))
        )
        with (
            patch.object(
                self.catalog, "ingest", side_effect=OSError(28, "fixture full disk")
            ),
            patch.object(
                self.catalog, "save", side_effect=OSError(28, "fixture full disk")
            ),
        ):
            result = controller.refresh(scan=False)
        self.assertEqual(calls, [("torrent-stop", {"ids": [7]})])
        self.assertEqual(torrent["status"], 0)
        self.assertEqual(record["metadata_fetch"]["phase"], "fetching")
        self.assertTrue(record["metadata_fetch"]["restore_started"])
        self.assertEqual(self.catalog.path.read_bytes(), durable_before)
        self.assertNotIn(
            "restore_started",
            json.loads(durable_before)["torrents"]["a" * 40]["metadata_fetch"],
        )
        self.assertEqual(result["queue"][0]["status"], "guard_retry_pending")
        self.assertEqual(result["queue"][0]["error"], "OSError")

    def test_failed_native_finalize_does_not_block_next_episode_tracking(self) -> None:
        self.catalog.ingest([self.torrent(episodes=2, completed=2)], now=100)
        first = self.catalog.select("series")
        second = next(
            row for row in self.catalog.state["items"].values() if row["episode"] == 2
        )
        current = [first["library_path"]]

        def rpc(method: str, _params: JsonObject) -> Any:
            if method == "Player.GetActivePlayers":
                return [{"playerid": 1, "type": "video"}]
            if method == "Player.GetItem":
                return {"item": {"file": current[0]}}
            if method == "Player.GetProperties":
                return {
                    "time": {"seconds": 12},
                    "totaltime": {"minutes": 40},
                    "speed": 1,
                }
            message = "fixture_old_file_missing"
            raise self.media.MediaError(message)

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc,
                lambda *_args: None,
                list,
                lambda: True,
                lambda *_args, **_kwargs: None,
            ),
        )
        controller.capture()
        current[0] = next(iter(second["assets"].values()))["library_path"]
        controller.capture()
        self.assertEqual(second["progress"]["position"], 12)
        self.assertEqual(controller.active["key"], second["content_key"])

    def test_next_episode_is_anchored_to_latest_watched_not_old_resume(self) -> None:
        self.catalog.ingest([self.torrent(episodes=12, completed=12)], now=100)
        by_episode = {
            row["episode"]: row for row in self.catalog.state["items"].values()
        }
        self.catalog.progress(
            by_episode[3]["content_key"], position=300, total=2400, now=110
        )
        self.catalog.progress(
            by_episode[10]["content_key"], position=0, total=2400, playcount=1, now=200
        )
        self.assertEqual(self.catalog.select("series")["episode"], 11)

    def test_next_episode_skips_unmarked_older_episodes_after_latest_completion(
        self,
    ) -> None:
        self.catalog.ingest([self.torrent(episodes=12, completed=12)], now=100)
        tenth = next(
            row for row in self.catalog.state["items"].values() if row["episode"] == 10
        )
        self.catalog.progress(
            tenth["content_key"], position=0, total=2400, playcount=1, now=200
        )
        self.assertEqual(self.catalog.select("series")["episode"], 11)

    def test_explicit_manual_local_file_joins_durable_catalogue(self) -> None:
        file = self.download / "Manual.Movie.2024.mkv"
        file.write_bytes(b"x" * 1024)
        self.catalog.add_local([file], "movies")
        chosen = self.catalog.select("movies")
        self.assertEqual(Path(chosen["source_path"]), file)
        self.catalog.progress(chosen["content_key"], position=600, total=5400, now=200)
        self.catalog.add_local([file], "movies")
        self.assertEqual(self.catalog.select("movies")["resume"]["position"], 600)
        self.assertFalse(
            self.catalog.state["sources"][chosen["torrent_hash"]].get(
                "managed_queue", False
            )
        )

    def test_explicit_new_add_of_previous_hash_rearms_queue_without_erasing_history(
        self,
    ) -> None:
        torrent = self.torrent(episodes=12, completed=1)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("series")
        self.catalog.progress(
            selected["content_key"], position=0, total=2400, playcount=1, now=110
        )
        record = self.catalog.state["torrents"]["a" * 40]
        record["queue_initialized"] = True
        record["metadata_fetch"] = {"phase": "timeout"}
        self.register_created(torrent, start=True)
        self.assertFalse(record["queue_initialized"])
        self.assertNotIn("metadata_fetch", record)
        self.assertEqual(
            self.catalog.state["items"][selected["content_key"]]["progress"][
                "playcount"
            ],
            1,
        )

    def test_metadata_arriving_after_owner_pause_never_starts_download(self) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        torrent.update(status=0, downloadLimit=77, downloadLimited=False)
        self.register_created(torrent, start=True)
        calls = []
        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                lambda *_args: {},
                lambda method, arguments: calls.append((method, arguments)),
                lambda: [torrent],
                lambda: False,
                lambda *_args, **_kwargs: None,
            ),
        )
        controller.refresh(scan=False)
        files = self.torrent(episodes=12, completed=0)
        torrent.update(files=files["files"], fileStats=files["fileStats"], status=0)
        calls.clear()
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "metadata_cancelled")
        self.assertFalse(self.catalog.state["sources"]["a" * 40]["start_after_setup"])
        self.assertNotIn("torrent-start", [method for method, _ in calls])
        self.assertFalse(any("files-wanted" in args for _, args in calls))

    def test_failed_initial_start_requires_explicit_retry_and_keeps_selected_batch(
        self,
    ) -> None:
        torrent = self.torrent(episodes=12, completed=0)
        torrent["status"] = 0
        self.register_created(torrent, start=True)
        calls, fail = [], [True]

        def rpc(method: str, arguments: Any) -> None:
            calls.append((method, arguments))
            if method == "torrent-start" and fail[0]:
                message = "fixture_disconnected"
                raise OSError(message)

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                lambda *_args: {},
                rpc,
                lambda: [torrent],
                lambda: False,
                lambda *_args, **_kwargs: None,
            ),
        )
        first = controller.refresh(scan=False)
        self.assertEqual(first["queue"][0]["status"], "start_retry_required")
        record = self.catalog.state["torrents"]["a" * 40]
        self.assertEqual(record["initial_start"], "failed")
        self.assertEqual(
            [s["wanted"] for s in torrent["fileStats"]], [True] * 10 + [False] * 2
        )
        calls.clear()
        self.assertEqual(
            controller.refresh(scan=False)["queue"][0]["status"], "start_retry_required"
        )
        self.assertEqual(calls, [])
        fail[0] = False
        self.register_created(torrent, start=True)
        self.assertEqual(controller.refresh(scan=False)["queue"][0]["status"], "queued")
        self.assertEqual(
            self.catalog.state["torrents"]["a" * 40]["initial_start"], "started"
        )
        self.assertEqual([method for method, _ in calls].count("torrent-start"), 1)

    def test_conflicting_show_ids_do_not_merge_episodes_without_episode_ids(
        self,
    ) -> None:
        first = {
            "file": "/missing/First.S01E01.mkv",
            "title": "Pilot",
            "season": 1,
            "episode": 1,
            "showtitle": "Same Show",
            "tvshowid": 1,
            "playcount": 1,
            "lastplayed": "2026-01-01 12:00:00",
        }
        second = {
            **first,
            "file": "/missing/Second.S01E01.mkv",
            "tvshowid": 2,
            "playcount": 0,
        }
        rows = {
            "VideoLibrary.GetTVShows": (
                "tvshows",
                [
                    {"tvshowid": 1, "title": "Same Show", "uniqueid": {"tvdb": "10"}},
                    {"tvshowid": 2, "title": "Same Show", "uniqueid": {"tvdb": "20"}},
                ],
            ),
            "VideoLibrary.GetMovies": ("movies", []),
            "VideoLibrary.GetEpisodes": ("episodes", [first, second]),
        }

        def rpc(method: str, _arguments: Any) -> Any:
            key, values = rows[method]
            return {key: values, "limits": {"total": len(values)}}

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc, None, None, lambda: True, lambda *_args, **_kwargs: None
            ),
        )
        controller.import_library()
        self.assertEqual(len(self.catalog.state["items"]), 2)
        self.assertEqual(
            {row["show_key"] for row in self.catalog.state["items"].values()},
            {"tvdb:10", "tvdb:20"},
        )

    def test_provider_enrichment_retains_history_across_identical_refreshes(
        self,
    ) -> None:
        torrent = self.torrent(episodes=1, completed=1)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("series")
        key = selected["content_key"]
        self.catalog.progress(key, position=731, total=2400, now=110)
        Path(selected["source_path"]).with_suffix(".nfo").write_text(
            "<episodedetails><title>Pilot</title><season>1</season><episode>1</episode>"
            '<uniqueid type="tvdb">101</uniqueid></episodedetails>'
        )
        self.catalog.ingest([torrent], now=120)
        self.catalog.ingest([torrent], now=130)
        self.assertEqual(len(self.catalog.state["items"]), 1)
        again = self.catalog.select("series")
        self.assertEqual(again["content_key"], key)
        self.assertEqual(again["resume"]["position"], 731)
        self.assertEqual(again["provider_key"], "tvdb:101")

    def test_sample_file_does_not_block_valid_season_queue(self) -> None:
        torrent = self.torrent(episodes=12, completed=0)
        torrent["files"].append(
            {"name": "Sample/sample.mkv", "length": 1024, "bytesCompleted": 0}
        )
        torrent["fileStats"].append({"wanted": True, "bytesCompleted": 0})
        self.catalog.ingest([torrent], now=100)
        plan = self.catalog.queue_plan(torrent, free_bytes=10**9)
        self.assertEqual(plan["status"], "plan")
        self.assertEqual(plan["files_wanted"], list(range(10)))
        self.assertIn(12, plan["files_unwanted"])

    def test_initial_rearm_does_not_redownload_previously_deleted_episode(self) -> None:
        torrent = self.torrent(episodes=12, completed=1)
        self.catalog.ingest([torrent], now=100)
        plan = self.catalog.queue_plan(torrent, free_bytes=10**9)
        self.catalog.queue_applied(torrent["hashString"], plan)
        selected = self.catalog.select("series")
        Path(selected["source_path"]).unlink()
        torrent["files"][0]["bytesCompleted"] = 0
        torrent["fileStats"][0]["bytesCompleted"] = 0
        self.register_created(torrent, start=True)
        self.catalog.ingest([torrent], now=120)
        plan = self.catalog.queue_plan(torrent, free_bytes=10**9)
        self.assertEqual(plan["files_wanted"], list(range(1, 11)))
        self.assertIn(0, plan["files_unwanted"])

    def controller_for(self, torrent: JsonObject, rpc: RPC) -> Any:
        """Create a controller whose only external writes go to the strict fixture."""
        return self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                lambda *_args: {},
                rpc,
                lambda: [torrent],
                lambda: False,
                lambda *_args, **_kwargs: None,
            ),
        )

    def test_same_basename_episodes_receive_distinct_library_paths(self) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        for number in (1, 2):
            relative = f"Show.S01E{number:02d} - Episode/episode.mkv"
            path = self.download / relative
            path.parent.mkdir()
            path.write_bytes(b"x" * 1024)
            torrent["files"].append(
                {"name": relative, "length": 1024, "bytesCompleted": 1024}
            )
            torrent["fileStats"].append({"wanted": True, "bytesCompleted": 1024})
        result = self.catalog.ingest([torrent], now=100)
        assets = [
            asset
            for item in self.catalog.state["items"].values()
            for asset in item["assets"].values()
        ]
        self.assertEqual(result["errors"], [])
        self.assertEqual(len({asset["library_path"] for asset in assets}), 2)
        self.assertTrue(all(asset["available"] for asset in assets))
        for asset in assets:
            self.assertEqual(
                Path(asset["library_path"]).resolve(), Path(asset["source_path"])
            )

    def test_malformed_nfo_does_not_block_an_unrelated_healthy_torrent(self) -> None:
        broken = self.torrent(name="Malformed.Show.S01.1080p", episodes=1, completed=1)
        healthy = self.torrent(
            name="Healthy.Show.S01.1080p", episodes=1, completed=1, digest="b" * 40
        )
        path = (self.download / broken["files"][0]["name"]).with_suffix(".nfo")
        documents = [
            "<episodedetails><season>²</season><episode>1</episode></episodedetails>",
            "<episodedetails>"
            + "<nested>" * 1100
            + "x"
            + "</nested>" * 1100
            + "</episodedetails>",
        ]
        controller = self.controller_for(broken, lambda *_args: None)
        controller.torrents = lambda: [broken, healthy]
        for document in documents:
            with self.subTest(document_bytes=len(document)):
                path.write_text(document)
                result = controller.refresh(scan=False)
                self.assertEqual(result["catalogue"], "ready")
                self.assertIn(
                    "0", self.catalog.state["torrents"]["b" * 40]["file_keys"]
                )
                self.assertTrue(
                    any(
                        item.get("show_title") == "Healthy Show"
                        for item in self.catalog.state["items"].values()
                    )
                )

    def test_nfo_parser_rejects_excessive_nesting(self) -> None:
        data = b"<movie>" + b"<nested>" * 1100 + b"</nested>" * 1100 + b"</movie>"
        with self.assertRaisesRegex(ValueError, "nfo_too_deep"):
            self.media.parse_nfo(data)

    def run_concurrency_subprocess(self, scenario: str) -> None:
        """Contain executor deadlocks behind a killable, bounded worker process."""
        worker_root = self.base / "concurrency-worker"
        worker_root.mkdir(mode=0o700)
        context = multiprocessing.get_context("spawn")
        process = context.Process(
            target=runpy.run_path,
            args=(str(Path(__file__).with_name("kodi_media_concurrency_worker.py")),),
            kwargs={
                "run_name": "__main__",
                "init_globals": {
                    "FIXTURE_PATH": str(Path(__file__).resolve()),
                    "SCENARIO": scenario,
                    "SCRATCH": str(worker_root),
                },
            },
            daemon=True,
        )
        process.start()
        try:
            process.join(8)
            if process.is_alive():
                self.fail(
                    "concurrency worker exceeded eight-second deadline: " + scenario
                )
            self.assertEqual(
                process.exitcode, 0, "concurrency worker failed: " + scenario
            )
        finally:
            if process.is_alive():
                process.kill()
            process.join(2)
            process.close()

    def test_source_disable_is_serialized_with_running_queue_transaction(self) -> None:
        self.run_concurrency_subprocess("source_disable")

    def test_reentrant_queue_cancellation_is_rechecked_before_initial_start(
        self,
    ) -> None:
        torrent = self.torrent(episodes=12, completed=0)
        torrent["status"] = 0
        self.register_created(torrent, start=True)
        methods = []

        def rpc(method: str, arguments: JsonObject) -> None:
            methods.append(method)
            if method == "torrent-set" and "files-wanted" in arguments:
                result = controller.register_source(
                    {"hash": "a" * 40, "managed_queue": False}
                )
                self.assertEqual(result["queue"]["status"], "unmanaged")

        controller = self.controller_for(torrent, rpc)
        controller.refresh(scan=False)
        self.assertNotIn("torrent-start", methods)

    def test_paused_new_add_clears_prior_timeout_without_starting_itself(self) -> None:
        torrent = self.torrent(episodes=12, completed=0)
        torrent["status"] = 0
        self.catalog.ingest([torrent], now=100)
        self.catalog.state["torrents"]["a" * 40]["metadata_fetch"] = {
            "phase": "timeout"
        }
        calls = []
        controller = self.controller_for(
            torrent, lambda method, arguments: calls.append((method, arguments))
        )
        controller.register_source(
            {
                "hash": "a" * 40,
                "managed_queue": True,
                "start_after_setup": False,
                "creation_instance": self.creation(torrent),
            }
        )
        prepared = controller.refresh(scan=False)
        self.assertEqual([method for method, _ in calls], ["torrent-set"])
        self.assertTrue(prepared["queue"][0]["paused"])
        self.assertEqual(torrent["status"], 0)
        calls.clear()
        torrent["status"] = 4
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "pending")
        self.assertEqual(calls, [])
        self.assertTrue(self.catalog.state["torrents"]["a" * 40]["queue_initialized"])
        self.assertEqual(
            [stat["wanted"] for stat in torrent["fileStats"]],
            [True] * 10 + [False] * 2,
        )
        self.assertNotIn("torrent-start", [method for method, _args in calls])

    def test_disk_reservations_do_not_include_a_different_filesystem(self) -> None:
        torrent = self.torrent(episodes=1, completed=0)
        other = self.torrent(episodes=1, completed=0, digest="b" * 40)
        separate_disk = (self.base / "other-disk").resolve()
        separate_disk.mkdir()
        other["downloadDir"] = str(separate_disk)
        other["files"][0]["length"] = 100 * 1024**3
        controller = self.controller_for(torrent, lambda *_args: None)

        def stat(path: Path, **_kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(st_dev=2 if path == separate_disk else 1)

        with (
            patch.object(self.media.Path, "stat", autospec=True, side_effect=stat),
            patch.object(
                self.media._torrent_module.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=50 * 1024**3),
            ),
        ):
            self.assertEqual(
                controller._free_for(torrent, [torrent, other]), 50 * 1024**3
            )
            other["downloadDir"] = str(separate_disk / "not-yet-created")
            self.assertEqual(
                controller._free_for(torrent, [torrent, other]), 50 * 1024**3
            )
            other["downloadDir"] = str(self.download)
            self.assertEqual(controller._free_for(torrent, [torrent, other]), 0)

    def test_reentrant_metadata_cancellation_restores_limits_without_start(
        self,
    ) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        torrent.update(status=0, downloadLimit=77, downloadLimited=False)
        self.register_created(torrent, start=True)
        calls = []

        def rpc(method: str, arguments: JsonObject) -> None:
            calls.append((method, arguments))
            if method == "torrent-set" and arguments.get("downloadLimit") == 1:
                controller.register_source({"hash": "a" * 40, "managed_queue": False})

        controller = self.controller_for(torrent, rpc)
        controller.refresh(scan=False)
        self.assertNotIn("torrent-start", [method for method, _args in calls])
        self.assertEqual(
            calls[-1],
            (
                "torrent-set",
                {"ids": [7], "downloadLimit": 77, "downloadLimited": False},
            ),
        )

    def test_busy_source_registration_is_bounded_and_does_not_mutate(self) -> None:
        controller = self.controller_for(self.torrent(), lambda *_args: None)
        with (
            patch.object(controller, "lock") as lock,
            patch.object(self.catalog, "register_source") as register,
        ):
            lock.acquire.return_value = False
            lock.__enter__.side_effect = AssertionError("unbounded_lock_attempt")
            with self.assertRaisesRegex(
                self.media.MediaError, "source_registration_busy"
            ):
                controller.register_source({"hash": "a" * 40, "managed_queue": False})
            lock.acquire.assert_called_once_with(timeout=2)
            lock.release.assert_not_called()
            register.assert_not_called()
            self.assertFalse(controller.wake.is_set())

    def test_episode_filename_takes_priority_over_season_folder_range(self) -> None:
        torrent = self.torrent(name="Show.S01E01-E12", episodes=0, completed=0)
        for number in (1, 2, 3):
            relative = f"Show.S01E01-E12/Show.S01E{number:02d}.mkv"
            torrent["files"].append(
                {"name": relative, "length": 1024, "bytesCompleted": 0}
            )
            torrent["fileStats"].append({"wanted": True, "bytesCompleted": 0})
        self.catalog.ingest([torrent], now=100)
        self.assertEqual(
            {item["episode"] for item in self.catalog.state["items"].values()},
            {1, 2, 3},
        )
        self.assertEqual(
            self.catalog.queue_plan(torrent, free_bytes=10**9)["status"], "plan"
        )

    def test_same_title_provider_shows_have_separate_native_metadata_folders(
        self,
    ) -> None:
        first = self.torrent(name="First.Release.S01", episodes=1, completed=1)
        second = self.torrent(
            name="Second.Release.S01", episodes=1, completed=1, digest="b" * 40
        )
        for torrent, provider in ((first, "10"), (second, "20")):
            show = (
                self.download / Path(torrent["files"][0]["name"]).parent / "tvshow.nfo"
            )
            show.write_text(
                '<tvshow><title>Same Show</title><uniqueid type="tvdb">'
                + provider
                + "</uniqueid></tvshow>"
            )
        self.catalog.ingest([first, second], now=100)
        folders = {
            Path(asset["library_path"]).parent.parent
            for item in self.catalog.state["items"].values()
            for asset in item["assets"].values()
        }
        self.assertEqual(len(folders), 2)
        self.assertEqual(
            {
                self.media.parse_nfo((folder / "tvshow.nfo").read_bytes()).findtext(
                    "uniqueid[@type='tvdb']"
                )
                for folder in folders
            },
            {"10", "20"},
        )

    def test_metadata_payload_reservation_does_not_pause_an_existing_batch(
        self,
    ) -> None:
        existing = self.torrent(name="Existing.Show.S01", episodes=10, completed=0)
        incoming = self.torrent(
            name="Incoming.Show.S01", episodes=100, completed=0, digest="b" * 40
        )
        for torrent in (existing, incoming):
            for file in torrent["files"]:
                file["length"] = 2 * 1024**3
        incoming.update(id=8, downloadLimit=1, downloadLimited=True)
        self.register_created(incoming, start=True)
        self.catalog.ingest([existing, incoming], now=100)
        self.catalog.state["torrents"]["a" * 40]["queue_initialized"] = True
        self.catalog.state["torrents"]["b" * 40]["metadata_fetch"] = {
            "phase": "fetching",
            "deadline": self.media.time.time() + 120,
            "download_limit": 77,
            "download_limited": False,
        }
        calls = []
        controller = self.controller_for(
            existing, lambda method, arguments: calls.append((method, arguments))
        )
        controller.torrents = lambda: [existing, incoming]
        with patch.object(
            self.media._torrent_module.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=100 * 1024**3),
        ):
            incoming["downloadLimited"] = False
            self.assertEqual(controller._free_for(existing, [existing, incoming]), 0)
            incoming["downloadLimited"] = True
            result = controller.refresh(scan=False)
        self.assertEqual(existing["status"], 4)
        self.assertNotIn(("torrent-stop", {"ids": [7]}), calls)
        self.assertEqual(
            [stat["wanted"] for stat in incoming["fileStats"]],
            [True] * 10 + [False] * 90,
        )
        self.assertEqual(
            next(plan for plan in result["queue"] if plan["torrent_hash"] == "b" * 40)[
                "status"
            ],
            "queued",
        )

    def test_readded_magnet_never_restores_a_removed_incarnations_limits(self) -> None:
        old = self.torrent(episodes=0, completed=0)
        old.update(status=0, downloadLimit=25, downloadLimited=True, addedDate=10)
        self.register_created(old, start=True)
        calls = []
        controller = self.controller_for(
            old, lambda method, arguments: calls.append((method, arguments))
        )
        controller.refresh(scan=False)
        self.catalog.state["torrents"]["a" * 40]["metadata_fetch"]["deadline"] = 0
        controller.torrents = list
        controller.refresh(scan=False)
        new = self.torrent(episodes=0, completed=0)
        new.update(
            id=8, addedDate=200, status=0, downloadLimit=77, downloadLimited=False
        )
        self.register_created(new, start=True)
        controller.torrents = lambda: [new]
        calls.clear()
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "metadata_pending")
        self.assertFalse(
            any(args.get("downloadLimit") == 25 for _method, args in calls)
        )
        self.assertEqual(
            self.catalog.state["torrents"]["a" * 40]["metadata_fetch"][
                "download_limit"
            ],
            77,
        )
        calls.clear()
        controller.close()
        self.assertIn(
            (
                "torrent-set",
                {"ids": [8], "downloadLimit": 77, "downloadLimited": False},
            ),
            calls,
        )

    def test_explicit_watched_episode_replay_does_not_change_automatic_next(
        self,
    ) -> None:
        self.catalog.ingest([self.torrent(episodes=2, completed=2)], now=100)
        first = self.catalog.select("series")
        self.catalog.progress(
            first["content_key"], position=0, total=2400, playcount=1, now=110
        )
        self.assertEqual(self.catalog.select("series")["episode"], 2)
        for path in (first["source_path"], first["library_path"]):
            with self.subTest(path=path):
                selected = self.catalog.select("series", root=Path(path))
                self.assertEqual(selected["asset_id"], first["asset_id"])
                self.assertEqual(selected["resume"]["playcount"], 1)
        self.assertEqual(self.catalog.select("series")["episode"], 2)

    def native_movie_fixture(self) -> Any:
        """Return an existing native movie and a strict read/set RPC boundary."""
        file = self.download / "Reset.Movie.2000.mkv"
        file.write_bytes(b"fixture video")
        self.catalog.add_local([file], "movies")
        selected = self.catalog.select("movies")
        native = {
            "movieid": 12,
            "title": "Reset Movie",
            "year": 2000,
            "file": selected["library_path"],
            "playcount": 1,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 0, "total": 6000},
        }
        writes = []

        def rpc(method: str, arguments: JsonObject) -> Any:
            if method == "VideoLibrary.GetMovies":
                rows = [native] if native.get("present", True) else []
                return {"movies": rows, "limits": {"total": len(rows)}}
            if method == "VideoLibrary.GetEpisodes":
                return {"episodes": [], "limits": {"total": 0}}
            if method == "VideoLibrary.GetTVShows":
                return {"tvshows": [], "limits": {"total": 0}}
            self.assertEqual(method, "VideoLibrary.SetMovieDetails")
            writes.append(arguments)
            return "OK"

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc, None, None, lambda: True, lambda *_args, **_kwargs: None
            ),
        )
        controller.import_library()
        progress = self.catalog.state["items"][selected["content_key"]]["progress"]
        self.catalog.progress(
            selected["content_key"],
            position=0,
            total=6000,
            playcount=1,
            now=progress["lastplayed"],
        )
        return controller, native, selected, writes

    def test_returning_native_identity_reacquires_path_and_restores_its_history(
        self,
    ) -> None:
        native = {
            "movieid": 1,
            "file": "/missing/reused.mkv",
            "title": "Original",
            "uniqueid": {"tmdb": "10"},
            "playcount": 1,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 731, "total": 2400},
        }
        controller, writes = self.native_rows_controller({"movies": [native]})
        controller.import_library()
        original_key = self.catalog.find_path(native["file"])
        native.update(
            movieid=2,
            title="Replacement",
            uniqueid={"tmdb": "20"},
            playcount=0,
            lastplayed="",
            resume={"position": 0, "total": 2400},
        )
        controller.import_library(restore=True)
        self.assertNotEqual(self.catalog.find_path(native["file"]), original_key)
        self.assertEqual(writes, [])
        native.update(movieid=3, title="Original", uniqueid={"tmdb": "10"})
        controller.import_library(restore=True)
        self.assertEqual(self.catalog.find_path(native["file"]), original_key)
        self.assertEqual(len(self.catalog.state["items"]), 2)
        self.assertEqual(len(writes), 1)
        method, restored = writes[0]
        self.assertEqual(method, "VideoLibrary.SetMovieDetails")
        self.assertEqual(restored["movieid"], 3)
        self.assertEqual(restored["playcount"], 1)
        self.assertEqual(restored["resume"]["position"], 731)

    def test_reused_native_path_keeps_conflicting_movies_and_history_separate(
        self,
    ) -> None:
        controller, native, selected, writes = self.native_movie_fixture()
        native["uniqueid"] = {"tmdb": "10"}
        controller.import_library()
        old_key = selected["content_key"]
        original = self.catalog.state["items"][old_key]
        original_progress = dict(original["progress"])
        original_assets = {
            key: dict(asset) for key, asset in original["assets"].items()
        }
        writes.clear()
        native.update(
            movieid=13,
            title="Replacement Movie",
            uniqueid={"tmdb": "20"},
            playcount=0,
            lastplayed="",
            resume={"position": 0, "total": 3000},
        )
        controller.import_library(restore=True)
        new_key = self.catalog.find_path(native["file"])
        self.assertNotEqual(new_key, old_key)
        stale_asset = next(iter(original_assets.values()))
        stale_entry = {
            "name": Path(stale_asset["source_path"]).name,
            "length": stale_asset["length"],
            "bytesCompleted": stale_asset["length"],
        }
        stale_torrent = {
            "hashString": stale_asset["torrent_hash"],
            "name": stale_asset["torrent_name"],
            "downloadDir": str(Path(stale_asset["source_path"]).parent),
            "files": [stale_entry],
            "fileStats": [{"wanted": True, "bytesCompleted": stale_asset["length"]}],
            "status": 0,
        }
        controller.torrents = lambda: [stale_torrent]
        controller.refresh(scan=False)
        controller.import_library(restore=True)
        controller.refresh(scan=False)
        self.assertEqual(self.catalog.find_path(native["file"]), new_key)
        self.assertEqual(len(self.catalog.state["items"]), 2)
        replacement = self.catalog.state["items"][new_key]
        self.assertEqual(replacement["provider_ids"], {"tmdb": "20"})
        self.assertEqual(replacement["progress"]["playcount"], 0)
        self.assertEqual(replacement["progress"]["position"], 0)
        self.assertEqual(original["provider_ids"], {"tmdb": "10"})
        self.assertEqual(original["progress"], original_progress)
        self.assertEqual(set(original["assets"]), set(original_assets))
        for key, prior in original_assets.items():
            retained = original["assets"][key]
            self.assertFalse(retained["available"])
            self.assertFalse(self.media._asset_available(retained))
            self.assertEqual(
                {field: retained[field] for field in prior if field != "available"},
                {
                    field: value
                    for field, value in prior.items()
                    if field != "available"
                },
            )
        self.assertEqual(writes, [])
        native.update(movieid=14, title="Reset Movie", uniqueid={"tmdb": "10"})
        controller.import_library(restore=True)
        controller.refresh(scan=False)
        self.assertEqual(self.catalog.find_path(native["file"]), old_key)
        self.assertTrue(
            all(
                asset["available"]
                for asset in original["assets"].values()
                if not asset.get("legacy")
            )
        )
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["movieid"], 14)
        self.assertEqual(writes[0]["playcount"], 1)

    def test_native_mark_unwatched_with_cleared_timestamp_is_preserved(self) -> None:
        controller, native, selected, writes = self.native_movie_fixture()
        native.update(playcount=0, lastplayed="")
        controller.import_library(restore=False)
        controller.import_library(restore=True)
        progress = self.catalog.state["items"][selected["content_key"]]["progress"]
        self.assertEqual(progress["playcount"], 0)
        self.assertEqual(writes, [])
        nfo = self.media.parse_nfo(
            Path(selected["library_path"]).with_suffix(".nfo").read_bytes()
        )
        self.assertEqual(nfo.findtext("playcount"), "0")

    def test_new_native_record_receives_preserved_history_after_scan(self) -> None:
        controller, native, selected, writes = self.native_movie_fixture()
        native.update(movieid=13, playcount=0, lastplayed="")
        controller.import_library(restore=True)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["movieid"], 13)
        self.assertEqual(writes[0]["playcount"], 1)
        self.assertEqual(
            self.catalog.state["items"][selected["content_key"]]["progress"][
                "playcount"
            ],
            1,
        )

    def test_observed_native_removal_prevents_id_reuse_from_clearing_history(
        self,
    ) -> None:
        controller, native, selected, writes = self.native_movie_fixture()
        native["present"] = False
        controller.import_library(restore=False)
        native.update(present=True, playcount=0, lastplayed="")
        controller.import_library(restore=True)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["playcount"], 1)
        self.assertEqual(
            self.catalog.state["items"][selected["content_key"]]["progress"][
                "playcount"
            ],
            1,
        )

    def test_shutdown_does_not_restore_limits_onto_a_readded_hash(self) -> None:
        old = self.torrent(episodes=0, completed=0)
        old.update(status=0, addedDate=10, downloadLimit=25, downloadLimited=True)
        self.register_created(old, start=True)
        calls = []
        controller = self.controller_for(
            old, lambda method, arguments: calls.append((method, arguments))
        )
        controller.refresh(scan=False)
        new = {
            **old,
            "id": 8,
            "addedDate": 200,
            "downloadLimit": 77,
            "downloadLimited": False,
        }
        controller.torrents = lambda: [new]
        calls.clear()
        controller.close()
        self.assertEqual(calls, [])

    def test_mark_unwatched_is_not_reversed_by_an_unchanged_alternate_encode(
        self,
    ) -> None:
        controller, native, selected, writes = self.native_movie_fixture()
        alternate = {
            **native,
            "movieid": 13,
            "file": "/missing/Alternate.Reset.Movie.mkv",
        }
        original_rpc = controller.rpc

        def rpc(method: str, arguments: JsonObject) -> Any:
            if method == "VideoLibrary.GetMovies":
                return {"movies": [native, alternate], "limits": {"total": 2}}
            return original_rpc(method, arguments)

        controller.rpc = rpc
        controller.import_library()
        native.update(playcount=0, lastplayed="")
        controller.import_library(restore=False)
        self.assertEqual(
            self.catalog.state["items"][selected["content_key"]]["progress"][
                "playcount"
            ],
            0,
        )
        controller.import_library(restore=True)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["movieid"], 13)
        self.assertEqual(writes[0]["playcount"], 0)
        self.assertEqual(writes[0]["resume"], {"position": 0, "total": 6000})

    def test_finalize_remembers_native_watched_state_before_an_immediate_clear(
        self,
    ) -> None:
        controller, native, selected, _writes = self.native_movie_fixture()
        native.update(playcount=0, lastplayed="")
        controller.import_library()
        original_rpc = controller.rpc

        def rpc(method: str, arguments: JsonObject) -> Any:
            if method == "Files.GetFileDetails":
                return {
                    "filedetails": {
                        "playcount": 1,
                        "resume": {"position": 0, "total": 6000},
                    }
                }
            return original_rpc(method, arguments)

        controller.rpc = rpc
        controller.active = {
            "key": selected["content_key"],
            "file": selected["library_path"],
            "position": 5900,
            "total": 6000,
            "playcount": 0,
        }
        controller._finalize()
        controller.import_library(restore=True)
        self.assertEqual(
            self.catalog.state["items"][selected["content_key"]]["progress"][
                "playcount"
            ],
            0,
        )

    def test_refill_budgets_existing_watched_but_incomplete_wanted_files(self) -> None:
        torrent = self.torrent(episodes=20, completed=0)
        self.catalog.reserve_bytes = 10
        self.catalog.ingest([torrent], now=100)
        self.catalog.queue_applied(
            torrent["hashString"], {"status": "plan", "files_wanted": list(range(10))}
        )
        for index, stats in enumerate(torrent["fileStats"]):
            stats["wanted"] = index < 10
            if index < 10:
                key = self.catalog.state["torrents"][torrent["hashString"]][
                    "file_keys"
                ][str(index)]
                self.catalog.progress(key, position=0, total=2400, playcount=1, now=110)
        result = self.catalog.queue_plan(torrent, free_bytes=15 * 1024 + 10)
        self.assertEqual(result["status"], "low_disk")
        self.assertEqual(result["required_bytes"], 20 * 1024 + 10)
        self.assertEqual(
            [row["wanted"] for row in torrent["fileStats"]], [True] * 10 + [False] * 10
        )

    def test_metadata_timeout_cleanup_does_not_depend_on_disk_lookup(self) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        torrent.update(status=0, downloadLimit=77, downloadLimited=False)
        self.register_created(torrent, start=True)
        calls = []
        controller = self.controller_for(
            torrent, lambda method, arguments: calls.append((method, arguments))
        )
        controller.refresh(scan=False)
        record = self.catalog.state["torrents"]["a" * 40]
        record["metadata_fetch"]["deadline"] = 0
        torrent["downloadDir"] = str(self.download / "not-created" / "season")
        calls.clear()
        with patch.object(
            self.media._torrent_module.shutil,
            "disk_usage",
            side_effect=FileNotFoundError,
        ):
            result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "metadata_timeout")
        self.assertEqual(record["metadata_fetch"]["phase"], "timeout")
        self.assertEqual(
            calls,
            [
                ("torrent-stop", {"ids": [7]}),
                (
                    "torrent-set",
                    {"ids": [7], "downloadLimit": 77, "downloadLimited": False},
                ),
            ],
        )

    def test_new_magnet_uses_space_of_nearest_existing_download_parent(self) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        torrent.update(
            status=0,
            downloadLimit=77,
            downloadLimited=False,
            downloadDir=str(self.download / "not-created" / "season"),
        )
        self.register_created(torrent, start=True)
        calls, checked = [], []
        controller = self.controller_for(
            torrent, lambda method, arguments: calls.append((method, arguments))
        )

        def disk_usage(directory: str | Path) -> SimpleNamespace:
            path = Path(directory)
            if not path.is_dir():
                raise FileNotFoundError
            checked.append(path)
            return SimpleNamespace(free=10**9)

        with patch.object(
            self.media._torrent_module.shutil, "disk_usage", side_effect=disk_usage
        ):
            result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "metadata_pending")
        self.assertEqual(set(checked), {self.download.resolve()})
        self.assertIn(("torrent-start", {"ids": [7]}), calls)

    def test_accepted_refresh_after_close_cannot_restart_metadata_fetch(self) -> None:
        self.run_concurrency_subprocess("accepted_after_close")

    def native_rows_controller(self, rows: JsonObject) -> tuple[Any, list[Any]]:
        """Provide strict native enumeration and capture only supported setters."""
        writes = []

        def rpc(method: str, arguments: JsonObject) -> Any:
            getters = {
                "VideoLibrary.GetMovies": "movies",
                "VideoLibrary.GetEpisodes": "episodes",
                "VideoLibrary.GetTVShows": "tvshows",
            }
            if method in getters:
                key = getters[method]
                page = rows.get(key, [])
                return {key: page, "limits": {"total": len(page)}}
            self.assertIn(
                method,
                {"VideoLibrary.SetMovieDetails", "VideoLibrary.SetEpisodeDetails"},
            )
            writes.append((method, arguments))
            return "OK"

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc, None, None, lambda: True, lambda *_args, **_kwargs: None
            ),
        )
        return controller, writes

    def test_initial_timestampless_duplicate_progress_is_merged_before_restore(
        self,
    ) -> None:
        for watched in (0, 1):
            for reverse in (False, True):
                with self.subTest(watched=watched, reverse=reverse):
                    suffix = f"{watched}-{reverse}"
                    self.catalog = self.media.MediaCatalog(
                        self.base / ("state-" + suffix),
                        self.base / ("library-" + suffix),
                        self.archive,
                        minimum_size=1,
                    )
                    blank = {
                        "movieid": 1,
                        "file": "/missing/first.mkv",
                        "title": "Same Movie",
                        "year": 2000,
                        "uniqueid": {"tmdb": "10"},
                        "lastplayed": "",
                        "playcount": 0,
                        "resume": {"position": 0, "total": 2400},
                    }
                    positive = {
                        **blank,
                        "movieid": 2,
                        "file": "/missing/second.mkv",
                        "playcount": watched,
                        "resume": {"position": 731, "total": 2400},
                    }
                    rows = [positive, blank] if reverse else [blank, positive]
                    controller, writes = self.native_rows_controller({"movies": rows})
                    controller.import_library(restore=True)
                    self.assertEqual(len(self.catalog.state["items"]), 1)
                    item = next(iter(self.catalog.state["items"].values()))
                    self.assertEqual(item["progress"]["position"], 731)
                    self.assertEqual(item["progress"]["playcount"], watched)
                    self.assertEqual(
                        writes,
                        [
                            (
                                "VideoLibrary.SetMovieDetails",
                                {
                                    "movieid": 1,
                                    "playcount": watched,
                                    "resume": {"position": 731, "total": 2400},
                                },
                            )
                        ],
                    )

    def test_all_movie_provider_aliases_reconcile_an_imdb_only_copy(self) -> None:
        native = {
            "movieid": 1,
            "file": "/missing/first.mkv",
            "title": "Same Movie",
            "year": 2000,
            "uniqueid": {"tmdb": "10", "imdb": "tt001"},
            "lastplayed": "2026-01-01 12:00:00",
            "playcount": 1,
            "resume": {"position": 731, "total": 2400},
        }
        rows = {"movies": [native]}
        controller, _writes = self.native_rows_controller(rows)
        controller.import_library()
        key = next(iter(self.catalog.state["items"]))
        rows["movies"].append(
            {
                **native,
                "movieid": 2,
                "file": "/missing/second.mkv",
                "title": "Translated Movie",
                "uniqueid": {"imdb": "tt001"},
                "lastplayed": "",
                "playcount": 0,
                "resume": {"position": 0, "total": 2400},
            }
        )
        controller.import_library(restore=True)
        self.assertEqual(list(self.catalog.state["items"]), [key])
        self.assertEqual(
            self.catalog.state["items"][key]["provider_ids"],
            {"tmdb": "10", "imdb": "tt001"},
        )
        self.assertEqual(self.catalog.state["items"][key]["progress"]["position"], 731)

    def test_title_history_enrichment_keeps_conflicting_show_providers_separate(
        self,
    ) -> None:
        episode = {
            "episodeid": 1,
            "file": "/missing/Same.Show.S01E01.mkv",
            "title": "First episode",
            "showtitle": "Same Show",
            "season": 1,
            "episode": 1,
            "tvshowid": 1,
            "uniqueid": {},
            "playcount": 1,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 731, "total": 2400},
        }
        controller, _writes = self.native_rows_controller(
            {
                "episodes": [episode],
                "tvshows": [{"tvshowid": 1, "title": "Same Show", "uniqueid": {}}],
            }
        )
        controller.import_library()
        original_key = next(iter(self.catalog.state["items"]))
        torrents = []
        for digest, provider in (("a" * 40, "10"), ("b" * 40, "20")):
            torrent = self.torrent(
                name=f"Release.{provider}.S01", episodes=1, completed=1, digest=digest
            )
            show = (
                self.download / Path(torrent["files"][0]["name"]).parent / "tvshow.nfo"
            )
            show.write_text(
                '<tvshow><title>Same Show</title><uniqueid type="tvdb">'
                + provider
                + "</uniqueid></tvshow>"
            )
            torrents.append(torrent)
            self.catalog.ingest([torrent], now=100)
        self.assertEqual(len(self.catalog.state["items"]), 2)
        original = self.catalog.state["items"][original_key]
        self.assertEqual(original["progress"]["position"], 731)
        self.assertEqual(original["show_provider_ids"], {"tvdb": "10"})
        other_key = self.catalog.state["torrents"]["b" * 40]["file_keys"]["0"]
        self.assertNotEqual(other_key, original_key)
        self.assertEqual(self.catalog.state["items"][other_key].get("progress", {}), {})
        self.assertEqual(
            self.catalog.state["items"][other_key]["show_provider_ids"], {"tvdb": "20"}
        )

    def test_paused_new_series_selects_ten_before_any_manual_resume(self) -> None:
        torrent = self.torrent(episodes=24, completed=0)
        torrent["status"] = 0
        self.register_created(torrent, start=False)
        calls = []
        controller = self.controller_for(
            torrent, lambda method, arguments: calls.append((method, arguments))
        )
        result = controller.refresh(scan=False)
        self.assertEqual(
            [row["wanted"] for row in torrent["fileStats"]], [True] * 10 + [False] * 14
        )
        self.assertEqual(torrent["status"], 0)
        self.assertNotIn("torrent-start", [method for method, _ in calls])
        self.assertTrue(result["queue"][0]["paused"])
        self.assertTrue(self.catalog.state["torrents"]["a" * 40]["queue_initialized"])

    def test_finalize_preserves_valid_zero_resume_after_a_periodic_sample(self) -> None:
        file = self.download / "Reset.Movie.2000.mkv"
        file.write_bytes(b"fixture video")
        self.catalog.add_local([file], "movies")
        selected = self.catalog.select("movies")
        native = {
            "movieid": 12,
            "title": "Reset Movie",
            "year": 2000,
            "file": selected["library_path"],
            "playcount": 0,
            "lastplayed": "",
            "resume": {"position": 0, "total": 2400},
        }
        controller, writes = self.native_rows_controller({"movies": [native]})
        controller.import_library()
        self.catalog.progress(
            selected["content_key"], position=731, total=2400, now=110
        )
        controller.active = {
            "key": selected["content_key"],
            "file": selected["library_path"],
            "position": 731,
            "total": 2400,
            "playcount": 0,
        }
        original_rpc = controller.rpc

        def rpc(method: str, arguments: JsonObject) -> Any:
            if method == "Files.GetFileDetails":
                return {"filedetails": dict(native)}
            return original_rpc(method, arguments)

        controller.rpc = rpc
        controller._finalize()
        self.assertEqual(
            self.catalog.state["items"][selected["content_key"]]["progress"][
                "position"
            ],
            0,
        )
        controller.import_library(restore=True)
        self.assertTrue(
            all(arguments["resume"]["position"] == 0 for _, arguments in writes)
        )

    def test_same_second_readded_hash_does_not_receive_old_metadata_cleanup(
        self,
    ) -> None:
        old = self.torrent(episodes=0, completed=0)
        old.update(status=0, addedDate=10, downloadLimit=25, downloadLimited=True)
        self.register_created(old, start=True)
        calls = []
        controller = self.controller_for(
            old, lambda method, arguments: calls.append((method, arguments))
        )
        controller.refresh(scan=False)
        replacement = {**old, "id": 8, "downloadLimit": 77, "downloadLimited": False}
        controller.torrents = lambda: [replacement]
        calls.clear()
        controller.close()
        self.assertEqual(calls, [])
        self.assertEqual(replacement["downloadLimit"], 77)
        self.assertFalse(replacement["downloadLimited"])

    def test_numbered_nfo_clears_an_existing_ambiguous_episode(self) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        torrent["files"] = [
            {"name": "Pilot.mkv", "length": 1024, "bytesCompleted": 1024}
        ]
        torrent["fileStats"] = [{"wanted": True, "bytesCompleted": 1024}]
        path = self.download / "Pilot.mkv"
        path.write_bytes(b"x" * 1024)
        self.catalog.register_source({"hash": "a" * 40, "media_type": "series"})
        self.catalog.ingest([torrent], now=100)
        key = self.catalog.state["torrents"]["a" * 40]["file_keys"]["0"]
        self.assertTrue(self.catalog.state["items"][key]["ambiguous"])
        path.with_suffix(".nfo").write_text(
            "<episodedetails><title>Pilot</title><season>1</season><episode>1</episode></episodedetails>"
        )
        self.catalog.ingest([torrent], now=110)
        self.assertFalse(self.catalog.state["items"][key].get("ambiguous"))
        selected = self.catalog.select("series")
        self.assertEqual((selected["season"], selected["episode"]), (1, 1))
        self.assertEqual(
            self.catalog.queue_plan(torrent, free_bytes=10**9),
            {
                "status": "plan",
                "files_wanted": [],
                "files_unwanted": [],
                "required_bytes": 0,
                "initial": True,
                "ready": 1,
            },
        )
        self.catalog.state["torrents"]["a" * 40]["queue_initialized"] = True
        self.assertEqual(
            self.catalog.queue_plan(torrent, free_bytes=10**9),
            {"status": "exhausted", "ready": 1},
        )

    def test_low_space_pause_updates_snapshot_before_next_torrent_budget(self) -> None:
        first = self.torrent(episodes=10, completed=0)
        second = self.torrent(
            name="Other.Show.S01",
            episodes=1,
            completed=0,
            digest="b" * 40,
            native_id=8,
        )
        for entry in first["files"]:
            entry["length"] = 2048
        self.catalog.reserve_bytes = 10
        calls = []
        controller = self.controller_for(
            first, lambda method, arguments: calls.append((method, arguments))
        )
        controller.torrents = lambda: [first, second]
        with patch.object(
            self.media._torrent_module.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=15 * 1024 + 10),
        ):
            result = controller.refresh(scan=False)
        self.assertEqual(first["status"], 0)
        self.assertEqual(second["status"], 4)
        self.assertEqual(
            [row["status"] for row in result["queue"]], ["low_disk", "queued"]
        )
        self.assertNotIn(("torrent-stop", {"ids": [8]}), calls)

    def test_retained_completed_asset_recovers_after_temporary_file_outage(
        self,
    ) -> None:
        torrent = self.torrent(episodes=1, completed=1)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("series")
        self.catalog.progress(
            selected["content_key"], position=731, total=2400, now=110
        )
        self.catalog.ingest([], now=120)
        source = Path(selected["source_path"])
        hidden = source.with_suffix(".temporarily-hidden")
        source.rename(hidden)
        self.catalog.ingest([], now=130)
        with self.assertRaisesRegex(self.media.MediaError, "no_completed_media"):
            self.catalog.select("series")
        hidden.rename(source)
        self.catalog.ingest([], now=140)
        recovered = self.catalog.select("series")
        self.assertEqual(recovered["asset_id"], selected["asset_id"])
        self.assertEqual(recovered["resume"]["position"], 731)

    def test_all_controller_writers_are_rejected_after_lease_release(self) -> None:
        torrent = self.torrent(episodes=0, completed=0)
        calls, released = [], []
        controller = self.controller_for(
            torrent, lambda method, arguments: calls.append((method, arguments))
        )
        controller.writer_lease = SimpleNamespace(close=lambda: released.append(True))
        controller.close()
        before = self.catalog.path.read_bytes()
        operations = [
            controller.refresh,
            controller.capture,
            controller.index_pending,
            controller.import_library,
            controller.start_monitor,
            lambda: controller.import_file_history([]),
            lambda: controller.register_source({"hash": "b" * 40}),
            lambda: controller.add_local([], "movies"),
        ]
        for operation in operations:
            with (
                self.subTest(operation=operation),
                self.assertRaisesRegex(
                    self.media.MediaError, "media_controller_closed"
                ),
            ):
                operation()
        controller.close()
        self.assertEqual(released, [True])
        self.assertEqual(calls, [])
        self.assertEqual(self.catalog.path.read_bytes(), before)

    def test_shutdown_retains_lease_until_inflight_queue_writer_finishes(self) -> None:
        self.run_concurrency_subprocess("shutdown_lease")

    def test_returning_movie_alias_requires_present_original_target(self) -> None:
        cases = ("removed", "retargeted", "dangling", "missing_provider")
        for index, case in enumerate(cases):
            with self.subTest(case=case):
                if index:
                    self.setUp()
                controller, native, selected, _writes = self.native_movie_fixture()
                self.addCleanup(controller.close)
                native["uniqueid"] = {"tmdb": "10"}
                controller.import_library()
                original = self.catalog.state["items"][selected["content_key"]]
                progress = dict(original["progress"])
                native.update(
                    movieid=13,
                    title="Replacement Movie",
                    uniqueid={"tmdb": "20"},
                    playcount=0,
                    lastplayed="",
                    resume={"position": 0, "total": 3000},
                )
                controller.import_library(restore=True)
                replacement = self.catalog.find_path(selected["source_path"])
                self.assertNotEqual(replacement, selected["content_key"])
                alias = Path(native["file"])
                native.update(movieid=14, title="Reset Movie", uniqueid={"tmdb": "10"})
                if case == "missing_provider":
                    native["uniqueid"] = {}
                else:
                    alias.unlink()
                    if case != "removed":
                        target = self.download / "Other.Movie.mkv"
                        if case == "retargeted":
                            target.write_bytes(b"other fixture movie")
                        alias.symlink_to(target)
                controller.import_library(restore=True)
                self.assertEqual(
                    self.catalog.find_path(selected["source_path"]), replacement
                )
                self.assertEqual(original["progress"], progress)
                self.assertEqual(len(self.catalog.state["items"]), 2)
