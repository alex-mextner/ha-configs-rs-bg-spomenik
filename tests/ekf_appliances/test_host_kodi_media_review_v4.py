"""Focused regressions for the fourth combined media review."""

# Preserve nonpackage pytest/unittest discovery and real unittest assertions.
# ruff: noqa: PT009, PT027, INP001
import copy
import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

fixture = SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_host_kodi_media.py")))
)

RESTARTED_EPOCH = "00000000-0000-0000-0000-000000000001:701:1001"


class KodiMediaReviewTests(unittest.TestCase):
    """Exercise real controller methods with isolated service models."""

    @classmethod
    def setUpClass(cls) -> None:
        fixture.KodiMediaTests.setUpClass()
        cls.media = fixture.KodiMediaTests.media

    def setUp(self) -> None:
        self.fixture = fixture.KodiMediaTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.catalog = self.fixture.catalog
        self.download = self.fixture.download
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def controller(self, rows: list[dict[str, Any]]) -> Any:
        def rpc(method: str, arguments: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((method, copy.deepcopy(arguments)))
            for row in rows:
                if (
                    row["id"] not in arguments["ids"]
                    and row["hashString"] not in arguments["ids"]
                ):
                    continue
                if method == "torrent-stop":
                    row["status"] = 0
                elif method == "torrent-start":
                    row["status"] = 4
                elif method == "torrent-set":
                    for field in ("downloadLimit", "downloadLimited"):
                        if field in arguments:
                            row[field] = arguments[field]
            return {}

        return self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                lambda *_args: {},
                rpc,
                lambda: copy.deepcopy(rows),
                lambda: False,
                lambda *_args, **_kwargs: None,
            ),
        )

    def fetching(self, *, episodes: int = 0) -> tuple[Any, dict[str, Any]]:
        torrent = self.fixture.torrent(episodes=episodes, completed=0)
        torrent.update(
            status=4,
            downloadLimit=1,
            downloadLimited=True,
            _daemon_epoch=fixture.FIXTURE_EPOCH,
            _rpc_session="session-a",
        )
        self.fixture.register_created(torrent, start=True)
        self.catalog.ingest([torrent], now=100)
        record = self.catalog.state["torrents"][torrent["hashString"]]
        record["metadata_fetch"] = {
            "phase": "fetching",
            "deadline": 4_000_000_000,
            "added_at": torrent["addedDate"],
            "native_id": torrent["id"],
            "daemon_epoch": fixture.FIXTURE_EPOCH,
            "download_limit": 25,
            "download_limited": True,
            "queue_generation": self.catalog.state["sources"][
                torrent["hashString"]
            ].get("queue_generation"),
        }
        return self.controller([torrent]), torrent

    def test_deleted_completed_unwatched_episode_does_not_block_refill(self) -> None:
        torrent = self.fixture.torrent(episodes=20, completed=10)
        self.catalog.ingest([torrent], now=100)
        record = self.catalog.state["torrents"][torrent["hashString"]]
        record["queue_initialized"] = True
        for index in range(9):
            self.catalog.progress(
                record["file_keys"][str(index)],
                position=0,
                total=2400,
                playcount=1,
                now=110 + index,
            )
        Path(self.download / torrent["files"][9]["name"]).unlink()
        for index, stat in enumerate(torrent["fileStats"]):
            stat["wanted"] = index < 10
        self.catalog.ingest([torrent], now=200)
        plan = self.catalog.queue_plan(torrent, free_bytes=10**10)
        self.assertEqual(plan["status"], "plan")
        self.assertEqual(plan["files_wanted"], list(range(10, 20)))

    def test_known_incomplete_state_survives_torrent_removal(self) -> None:
        torrent = self.fixture.torrent(episodes=1, completed=1)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("series")
        torrent["files"][0]["bytesCompleted"] = 10
        torrent["fileStats"][0]["bytesCompleted"] = 10
        self.catalog.ingest([torrent], now=200)
        with self.assertRaises(self.media.MediaError):
            self.catalog.select_exact(
                selected["content_key"], selected["torrent_hash"], selected["asset_id"]
            )
        self.catalog.ingest([], now=300)
        with self.assertRaises(self.media.MediaError):
            self.catalog.select_exact(
                selected["content_key"], selected["torrent_hash"], selected["asset_id"]
            )

    def test_incomplete_replacement_retires_previous_exact_asset(self) -> None:
        original = self.fixture.torrent(episodes=1, completed=1)
        self.catalog.ingest([original], now=100)
        selected = self.catalog.select("series")
        replacement = copy.deepcopy(original)
        replacement.update(id=8, hashString="b" * 40, addedDate=20)
        replacement["files"][0]["bytesCompleted"] = 10
        replacement["fileStats"][0]["bytesCompleted"] = 10
        self.catalog.ingest([replacement], now=200)
        with self.assertRaises(self.media.MediaError):
            self.catalog.select_exact(
                selected["content_key"], selected["torrent_hash"], selected["asset_id"]
            )
        self.catalog.ingest([original, replacement], now=300)
        with self.assertRaises(self.media.MediaError):
            self.catalog.select_exact(
                selected["content_key"], selected["torrent_hash"], selected["asset_id"]
            )

    def test_owned_library_link_follows_download_directory_relocation(self) -> None:
        torrent = self.fixture.torrent(episodes=1, completed=1)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("series")
        old = Path(selected["source_path"])
        target = self.fixture.base / "moved" / torrent["files"][0]["name"]
        target.parent.mkdir(parents=True)
        old.rename(target)
        torrent["downloadDir"] = str(self.fixture.base / "moved")
        self.catalog.ingest([torrent], now=200)
        self.catalog.ingest([torrent], now=300)
        current = self.catalog.select_exact(
            selected["content_key"], selected["torrent_hash"], selected["asset_id"]
        )
        self.assertEqual(Path(current["library_path"]).resolve(), target)
        self.assertEqual(current["source_path"], str(target))

    def test_uninitialized_queue_stops_before_failed_persistence_on_full_disk(
        self,
    ) -> None:
        torrent = self.fixture.torrent(episodes=12, completed=0)
        self.catalog.ingest([torrent], now=100)
        controller = self.controller([torrent])
        with (
            patch.object(
                self.media._torrent_module.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=0),
            ),
            patch.object(
                self.catalog, "ingest", side_effect=OSError(28, "fixture full disk")
            ),
            patch.object(
                self.catalog, "save", side_effect=OSError(28, "fixture full disk")
            ),
        ):
            controller.refresh(scan=False)
        self.assertEqual(torrent["status"], 0)
        self.assertTrue(any(method == "torrent-stop" for method, _ in self.calls))

    def _raw_episode_history(self) -> tuple[Any, str, dict[str, Any], Any]:
        """Create raw progress before native metadata becomes available."""
        torrent = self.fixture.torrent(episodes=1, completed=1)
        file = str(self.download / torrent["files"][0]["name"])
        rows: dict[str, Any] = {}
        controller, _writes = self.fixture.native_rows_controller(rows)
        controller.import_file_history(
            [
                {
                    "file": file,
                    "playcount": 0,
                    "lastplayed": "2026-01-01 12:00:00",
                    "resume": {"position": 731, "total": 2400},
                }
            ]
        )
        rows.update(
            episodes=[
                {
                    "episodeid": 1,
                    "file": file,
                    "title": "Pilot",
                    "showtitle": "Example Show",
                    "season": 1,
                    "episode": 1,
                    "tvshowid": 1,
                    "playcount": 0,
                    "lastplayed": "2026-01-01 12:00:00",
                    "resume": {"position": 731, "total": 2400},
                }
            ],
            tvshows=[
                {"tvshowid": 1, "title": "Example Show", "uniqueid": {"tvdb": "10"}}
            ],
        )
        return torrent, file, rows, controller

    def test_raw_file_history_upgrades_all_episode_metadata(self) -> None:
        torrent, file, _rows, controller = self._raw_episode_history()
        controller.import_library()
        imported_key = self.catalog.find_path(file)
        self.assertIsNotNone(imported_key)
        imported = self.catalog.state["items"][imported_key]
        self.assertEqual(imported["title"], "Pilot")
        self.assertEqual(imported["show_provider_ids"], {"tvdb": "10"})
        self.catalog.ingest([torrent], now=200)
        selected = self.catalog.select("series")
        self.assertEqual(selected["title"], "Pilot")
        self.assertEqual(selected["show_provider_ids"], {"tvdb": "10"})
        self.assertEqual((selected["season"], selected["episode"]), (1, 1))
        self.assertEqual(selected["resume"]["position"], 731)
        self.assertNotIn(
            "_filename_title", self.catalog.state["items"][selected["content_key"]]
        )

    def test_authored_episode_title_overrides_native_fallback(self) -> None:
        torrent, file, _rows, controller = self._raw_episode_history()
        controller.import_library()
        Path(file).with_suffix(".nfo").write_text(
            "<episodedetails><title>Authored episode</title>"
            "<season>1</season><episode>1</episode></episodedetails>",
            encoding="utf-8",
        )
        self.catalog.ingest([torrent], now=200)
        selected = self.catalog.select("series")
        self.assertEqual(selected["title"], "Authored episode")
        self.assertEqual(selected["show_provider_ids"], {"tvdb": "10"})
        self.assertEqual(selected["resume"]["position"], 731)

    def test_new_native_episode_title_replaces_retained_fallback(self) -> None:
        torrent, _file, rows, controller = self._raw_episode_history()
        controller.import_library()
        self.catalog.ingest([torrent], now=200)
        rows["episodes"][0]["title"] = "Updated native title"
        controller.import_library()
        self.catalog.ingest([torrent], now=300)
        selected = self.catalog.select("series")
        self.assertEqual(selected["title"], "Updated native title")
        self.assertEqual(selected["show_provider_ids"], {"tvdb": "10"})
        self.assertEqual(selected["resume"]["position"], 731)

    def test_same_content_file_transition_finalizes_previous_native_item(self) -> None:
        original = self.fixture.torrent(episodes=1, completed=1)
        alternate = self.fixture.torrent(
            name="Example.Show.S01.720p", episodes=1, completed=1, digest="b" * 40
        )
        self.catalog.ingest([original, alternate], now=100)
        key = self.catalog.state["torrents"]["a" * 40]["file_keys"]["0"]
        assets = list(self.catalog.state["items"][key]["assets"].values())
        active_file = [assets[0]["source_path"]]
        details: list[str] = []

        def rpc(method: str, arguments: dict[str, Any]) -> Any:
            if method == "Player.GetActivePlayers":
                return [{"type": "video", "playerid": 1}]
            if method == "Player.GetItem":
                return {"item": {"file": active_file[0]}}
            if method == "Player.GetProperties":
                return {
                    "time": {"seconds": 10},
                    "totaltime": {"minutes": 40},
                    "speed": 1,
                }
            self.assertEqual(method, "Files.GetFileDetails")
            details.append(arguments["file"])
            return {
                "filedetails": {
                    "playcount": 1,
                    "resume": {"position": 0, "total": 2400},
                }
            }

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc, None, None, lambda: True, lambda *_args, **_kwargs: None
            ),
        )
        controller.capture()
        active_file[0] = assets[1]["source_path"]
        controller.capture()
        self.assertEqual(details, [assets[0]["source_path"]])
        self.assertEqual(self.catalog.state["items"][key]["progress"]["playcount"], 1)

    def test_local_episode_retains_show_and_season_directory_context(self) -> None:
        file = self.download / "Example Show" / "Season 1" / "01 - Pilot.mkv"
        file.parent.mkdir(parents=True)
        file.write_bytes(b"x" * 1024)
        self.catalog.add_local([file], "series")
        selected = self.catalog.select("series")
        self.assertEqual((selected["season"], selected["episode"]), (1, 1))
        self.assertEqual(selected["show_title"], "Example Show")

    def test_unproven_daemon_renumbering_preserves_pending_recovery(self) -> None:
        controller, torrent = self.fetching()
        record = self.catalog.state["torrents"][torrent["hashString"]]
        record["metadata_fetch"]["deadline"] = 0
        torrent.update(id=27, _daemon_epoch=RESTARTED_EPOCH, _rpc_session="session-b")
        result = controller.refresh(scan=False)
        controller.close()
        self.assertEqual(self.calls, [])
        self.assertEqual(result["queue"][0]["status"], "creation_instance_changed")
        self.assertEqual(controller.last_error, "metadata_cleanup_pending")
        self.assertEqual(torrent["status"], 4)
        self.assertEqual(torrent["downloadLimit"], 1)
        self.assertTrue(torrent["downloadLimited"])
        saved = self.catalog.state["torrents"][torrent["hashString"]]["metadata_fetch"]
        self.assertEqual(saved["native_id"], 7)
        self.assertEqual(saved["daemon_epoch"], fixture.FIXTURE_EPOCH)

    def test_cleanup_addresses_verified_id_if_hash_is_readded(self) -> None:
        controller, torrent = self.fetching()
        record = self.catalog.state["torrents"][torrent["hashString"]]
        record["metadata_fetch"]["deadline"] = 0
        original_rpc = controller.torrent_rpc

        def replace_before_restore(method: str, arguments: dict[str, Any]) -> Any:
            if method == "torrent-set":
                torrent.update(id=8, downloadLimit=77, downloadLimited=False)
            return original_rpc(method, arguments)

        controller.torrent_rpc = replace_before_restore
        controller.refresh(scan=False)
        self.assertEqual(torrent["downloadLimit"], 77)
        self.assertFalse(torrent["downloadLimited"])

    def test_fresh_owner_pause_at_metadata_completion_cancels_start(self) -> None:
        controller, torrent = self.fetching(episodes=12)
        reads = [0]

        def snapshots() -> list[dict[str, Any]]:
            reads[0] += 1
            if reads[0] > 1:
                torrent["status"] = 0
            return copy.deepcopy([torrent])

        controller.torrents = snapshots
        controller.refresh(scan=False)
        self.assertFalse(any(method == "torrent-start" for method, _ in self.calls))
        self.assertFalse(
            self.catalog.state["sources"][torrent["hashString"]]["start_after_setup"]
        )
        self.assertEqual(torrent["status"], 0)

    def test_older_alias_edit_cannot_undo_new_unwatched_reset(self) -> None:
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case = fixture.KodiMediaTests()
                case.setUp()
                self.addCleanup(case.doCleanups)
                first = {
                    "movieid": 1,
                    "file": "/missing/a.mkv",
                    "title": "Same Movie",
                    "year": 2000,
                    "uniqueid": {"tmdb": "10"},
                    "playcount": 0,
                    "lastplayed": "2026-01-01 12:00:00",
                    "resume": {"position": 0, "total": 2400},
                }
                second = {
                    **first,
                    "movieid": 2,
                    "file": "/missing/b.mkv",
                    "playcount": 1,
                    "lastplayed": "2026-01-02 12:00:00",
                }
                rows = {"movies": [first, second]}
                controller, writes = case.native_rows_controller(rows)
                controller.import_library()
                first.update(
                    playcount=1,
                    lastplayed="2026-01-03 12:00:00",
                    resume={"position": 731, "total": 2400},
                )
                second.update(
                    playcount=0, lastplayed="", resume={"position": 0, "total": 2400}
                )
                rows["movies"] = [second, first] if reverse else [first, second]
                controller.import_library(restore=False)
                controller.import_library(restore=False)
                item = next(iter(case.catalog.state["items"].values()))
                self.assertEqual(item["progress"]["playcount"], 0)
                self.assertEqual(item["progress"]["position"], 0)
                self.assertEqual(writes, [])

    def test_stopped_ambiguous_metadata_does_not_reserve_other_queue_space(
        self,
    ) -> None:
        _old_controller, incoming = self.fetching(episodes=1)
        incoming["files"][0].update(name="Unknown/Finale.mkv", length=100 * 1024**3)
        self.catalog.state["sources"][incoming["hashString"]]["media_type"] = "series"
        other = self.fixture.torrent(
            name="Other.Show.S01.1080p",
            episodes=1,
            completed=0,
            digest="b" * 40,
            native_id=8,
        )
        other["files"][0]["length"] = 10 * 1024**3
        self.catalog.ingest([incoming, other], now=100)
        self.catalog.state["torrents"][other["hashString"]]["queue_initialized"] = True
        controller = self.controller([incoming, other])
        with patch.object(
            self.media._torrent_module.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=15 * 1024**3),
        ):
            result = controller.refresh(scan=False)
        plans = {plan["torrent_hash"]: plan for plan in result["queue"]}
        self.assertEqual(plans[incoming["hashString"]]["status"], "ambiguous_episodes")
        self.assertEqual(plans[other["hashString"]]["status"], "pending")
        self.assertEqual(other["status"], 4)
        self.assertNotIn(("torrent-stop", {"ids": [8]}), self.calls)

    def test_relocated_asset_preserves_an_owner_replacement_at_its_link(self) -> None:
        torrent = self.fixture.torrent(episodes=1, completed=1)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("series")
        destination = Path(selected["library_path"])
        destination.unlink()
        destination.write_bytes(b"owner replacement")
        source = Path(selected["source_path"])
        moved = self.fixture.base / "moved" / torrent["files"][0]["name"]
        moved.parent.mkdir(parents=True)
        source.rename(moved)
        torrent["downloadDir"] = str(self.fixture.base / "moved")
        self.catalog.ingest([torrent], now=200)
        self.assertEqual(destination.read_bytes(), b"owner replacement")
        self.assertFalse(destination.is_symlink())
        with self.assertRaises(self.media.MediaError):
            self.catalog.select_exact(
                selected["content_key"], selected["torrent_hash"], selected["asset_id"]
            )
