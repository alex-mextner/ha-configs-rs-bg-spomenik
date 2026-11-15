"""Batch manual local registration without losing deadline or saved history."""

# Existing test discovery uses unittest and nonpackage sibling imports.
# ruff: noqa: PT009, PT027, INP001
from __future__ import annotations

import copy
import importlib.util
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parents[2]


class LocalDirectoryRegistrationTests(unittest.TestCase):
    """Use real controller/catalogue/bridge entrypoints with physical I/O mocked."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "local_directory_host", ROOT / "scripts/host/ha-host-actions.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture host module unavailable"
            raise RuntimeError(message)
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-local-directory-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.paths = [
            self.download / (name + ".2020.mkv")
            for name in ("Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot")
        ]
        for path in self.paths:
            path.write_bytes(b"x" * 128)
        self.catalog = self.host._media_module.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "metainfo",
            minimum_size=1,
        )
        self.controller = self.host._media_module.MediaController(
            self.catalog,
            self.host._media_module.MediaServices(
                kodi_rpc=Mock(side_effect=AssertionError("unexpected Kodi RPC")),
                torrent_rpc=Mock(
                    side_effect=AssertionError("unexpected torrent write")
                ),
                torrents=list,
                kodi_running=lambda: False,
                audit=Mock(),
            ),
        )
        self.addCleanup(self.controller.close)
        self.clock = [0.0]
        self.opened: list[str] = []

    def rpc(self, method: str, params: dict[str, Any]) -> Any:
        if method == "Player.Open":
            self.opened.append(params["item"]["file"])
            return "OK"
        if method == "Player.GetActivePlayers":
            return [{"type": "video", "playerid": 1}]
        self.assertEqual(method, "Player.GetItem")
        return {"item": {"file": self.opened[-1]}}

    def boundary(self) -> ExitStack:
        stack = ExitStack()
        values = {
            "KODI_MEDIA_ENABLED": True,
            "MIN_VIDEO_SIZE": 1,
            "_media_controller": Mock(return_value=self.controller),
            "_new_power_guard": Mock(return_value=Mock(expected_revision="fixture")),
            "ensure_kodi_library_setup": Mock(return_value={}),
            "start_kodi": Mock(return_value={"kodi": "already_running"}),
            "wait_for_kodi_jsonrpc": Mock(return_value={}),
            "_media_rpc": Mock(side_effect=self.rpc),
        }
        for name, value in values.items():
            stack.enter_context(patch.object(self.host, name, value))
        stack.enter_context(
            patch.object(self.host.time, "monotonic", side_effect=lambda: self.clock[0])
        )
        return stack

    def seed_history(self) -> tuple[str, bytes]:
        previous = self.root / "Previously.2019.mkv"
        previous.write_bytes(b"prior movie")
        self.catalog.add_local([previous], "movies")
        key = self.catalog.find_path(previous)
        if key is None:
            message = "prior fixture identity missing"
            raise AssertionError(message)
        self.catalog.state["items"][key]["progress"] = {
            "playcount": 1,
            "position": 731,
            "total": 1200,
            "lastplayed": 10,
        }
        self.catalog.state["pending_scan"] = []
        self.catalog.save()
        return key, self.catalog.path.read_bytes()

    def test_six_plain_movies_stay_movies_and_the_directory_plays(self) -> None:
        with self.boundary():
            result = self.host.kodi_play_path({"path": str(self.download)})
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(result["selection"]["media_type"], "movies")
        self.assertEqual(len(self.opened), 1)
        self.assertTrue(
            all(
                item["media_type"] == "movies"
                for item in self.catalog.state["items"].values()
            )
        )
        self.assertFalse((self.root / "library" / "Series").exists())

    def test_local_batch_performs_one_durable_catalogue_write(self) -> None:
        media = self.host._media_module
        with (
            self.boundary(),
            patch.object(media, "_atomic_json", wraps=media._atomic_json) as write,
        ):
            self.controller.add_local(self.paths, "movies", deadline=25)
        self.assertEqual(write.call_count, 1)
        self.assertEqual(write.call_args.args[0], self.catalog.path)
        self.assertEqual(len(self.catalog.state["items"]), 6)

    def test_planning_expiry_preserves_saved_and_in_memory_history(self) -> None:
        _key, saved = self.seed_history()
        before = copy.deepcopy(self.catalog.state)

        def delayed_paths() -> Iterator[Path]:
            for path in self.paths:
                self.clock[0] += 10
                yield path

        with (
            self.boundary(),
            self.assertRaisesRegex(self.host.MediaError, "playback_deadline_exceeded"),
        ):
            self.controller.add_local(delayed_paths(), "movies", deadline=25)
        self.assertEqual(self.catalog.state, before)
        self.assertEqual(self.catalog.path.read_bytes(), saved)
        self.assertEqual(self.opened, [])

    def test_ingestion_expiry_saves_partial_provenance_and_stops_later_files(
        self,
    ) -> None:
        old_key, _saved = self.seed_history()
        processed: list[str] = []
        original = self.catalog._ingest_file

        def step(*args: Any, **kwargs: Any) -> Any:
            result = original(*args, **kwargs)
            processed.append(args[0]["files"][0]["name"])
            self.clock[0] += 10
            return result

        media = self.host._media_module
        with (
            self.boundary(),
            patch.object(self.catalog, "_ingest_file", side_effect=step),
            patch.object(media, "_atomic_json", wraps=media._atomic_json) as write,
            self.assertRaisesRegex(self.host.MediaError, "playback_deadline_exceeded"),
        ):
            self.host.kodi_play_path(
                {"path": str(self.download), "media_type": "movies"}
            )
        self.assertEqual(len(processed), 3)
        self.assertEqual(write.call_count, 1)
        self.assertEqual(self.opened, [])
        fresh = media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "metainfo",
            minimum_size=1,
        )
        self.assertEqual(fresh.state["pending_scan"], ["Movies"])
        self.assertEqual(fresh.state["items"][old_key]["progress"]["position"], 731)
        current = [item for key, item in fresh.state["items"].items() if key != old_key]
        self.assertEqual(len(current), 3)
        for item in current:
            asset = next(iter(item["assets"].values()))
            self.assertTrue(Path(asset["library_path"]).is_file())
            self.assertEqual(
                fresh.state["sources"][asset["torrent_hash"]]["source_name"],
                "Локальный файл",
            )
            self.assertFalse(
                fresh.state["sources"][asset["torrent_hash"]]["managed_queue"]
            )

    def test_explicit_series_and_episode_evidence_still_take_precedence(self) -> None:
        self.assertEqual(
            self.host.detect_media_type(
                self.download, self.paths, {"media_type": "series"}
            ),
            "series",
        )
        self.assertEqual(
            self.host.detect_media_type(
                self.download, [self.download / "Show.S01E01.mkv"]
            ),
            "series",
        )
