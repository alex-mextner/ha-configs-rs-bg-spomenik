"""Replay only an explicit completed watched directory, preserving its scope."""

# Existing test discovery uses unittest and nonpackage sibling imports.
# ruff: noqa: PT009, PT027, INP001
from __future__ import annotations

import copy
import importlib.util
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
DIGEST = "a" * 40
OTHER_DIGEST = "b" * 40
EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"


class WatchedDirectoryTests(unittest.TestCase):
    """Exercise actual manual/select routes with every physical boundary mocked."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "watched_directory_host", ROOT / "scripts/host/ha-host-actions.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture host module unavailable"
            raise RuntimeError(message)
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-watched-directory-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.download = self.root / "downloads"
        self.scope = self.download / "ShowA"
        self.catalog = self.host._media_module.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "metainfo",
            minimum_size=1,
        )
        self.torrents = [
            self.make_torrent(DIGEST, 7, "ShowA", [2, 1]),
            self.make_torrent(OTHER_DIGEST, 8, "ShowB", [1]),
        ]
        for torrent in self.torrents:
            self.catalog.register_source(
                {"hash": torrent["hashString"], "media_type": "series"}
            )
        self.catalog.ingest(self.torrents, now=100)
        for item in self.catalog.state["items"].values():
            item["progress"] = {
                "playcount": 1,
                "position": 0,
                "total": 1200,
                "lastplayed": 0,
            }
        self.catalog.save()
        self.controller = Mock(catalog=self.catalog)
        self.opened: list[str] = []

    def make_torrent(
        self, digest: str, native_id: int, show: str, episodes: list[int]
    ) -> dict[str, Any]:
        files = []
        for episode in episodes:
            name = f"{show}/{show}.S01E{episode:02d}.mkv"
            path = self.download / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * 128)
            files.append({"name": name, "length": 128, "bytesCompleted": 128})
        return {
            "id": native_id,
            "hashString": digest,
            "name": show,
            "downloadDir": str(self.download),
            "addedDate": 10,
            "doneDate": 100,
            "_daemon_epoch": EPOCH,
            "_rpc_session": "fixture-session",
            "status": 6,
            "files": files,
            "fileStats": [{"wanted": True, "bytesCompleted": 128} for _ in files],
        }

    def rpc(self, method: str, params: dict[str, Any]) -> Any:
        if method == "Player.Open":
            self.opened.append(params["item"]["file"])
            return "OK"
        if method == "Player.GetActivePlayers":
            return [{"type": "video", "playerid": 1}]
        self.assertEqual(method, "Player.GetItem")
        return {"item": {"file": self.opened[-1]}}

    def boundary(self) -> tuple[ExitStack, Mock]:
        stack = ExitStack()
        start = Mock(return_value={"kodi": "already_running"})
        values = {
            "KODI_MEDIA_ENABLED": True,
            "_media_controller": Mock(return_value=self.controller),
            "_new_power_guard": Mock(return_value=Mock(expected_revision="fixture")),
            "ensure_kodi_library_setup": Mock(return_value={}),
            "start_kodi": start,
            "wait_for_kodi_jsonrpc": Mock(return_value={}),
            "_media_rpc": Mock(side_effect=self.rpc),
            "transmission_torrents": Mock(return_value=self.torrents),
        }
        for name, value in values.items():
            stack.enter_context(patch.object(self.host, name, value))
        return stack, start

    def play(self, **extra: Any) -> dict[str, Any]:
        return self.host.kodi_play_path(
            {"path": str(self.scope), "media_type": "series", **extra}
        )

    def test_watched_directory_replays_legacy_first_episode_in_exact_torrent(
        self,
    ) -> None:
        before = copy.deepcopy(self.catalog.state)
        stack, _start = self.boundary()
        with stack:
            result = self.play(id=7)
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(result["selection"]["torrent_hash"], DIGEST)
        self.assertEqual(result["selection"]["asset_id"], DIGEST + ":1")
        self.assertEqual(result["selection"]["episode"], 1)
        self.assertEqual(self.opened, [result["selection"]["library_path"]])
        self.assertEqual(self.catalog.state, before)
        self.controller.add_local.assert_not_called()

    def test_other_torrent_id_cannot_replay_the_selected_directory(self) -> None:
        stack, start = self.boundary()
        with stack, self.assertRaisesRegex(self.host.MediaError, "no_completed_media"):
            self.play(id=8)
        start.assert_not_called()
        self.assertEqual(self.opened, [])

    def test_pending_next_episode_does_not_become_replay(self) -> None:
        for item in self.catalog.state["items"].values():
            if item["show_title"] != "ShowA":
                continue
            if item["episode"] == 1:
                item["progress"]["lastplayed"] = 100
            else:
                item["progress"] = {}
                asset = item["assets"][DIGEST + ":0"]
                asset["completed_at"] = 0
        self.torrents[0]["files"][0]["bytesCompleted"] = 0
        self.torrents[0]["fileStats"][0]["bytesCompleted"] = 0
        self.catalog.ingest(self.torrents, now=200)
        stack, start = self.boundary()
        with (
            stack,
            self.assertRaisesRegex(self.host.MediaError, "next_episode_not_downloaded"),
        ):
            self.play(id=7)
        start.assert_not_called()
        self.assertEqual(self.opened, [])

    def test_generic_series_selection_does_not_replay_watched_media(self) -> None:
        stack, start = self.boundary()
        with (
            stack,
            self.assertRaisesRegex(self.host.MediaError, "no_unwatched_episode"),
        ):
            self.host.kodi_media_select({"media_type": "series"})
        start.assert_not_called()
        self.assertEqual(self.opened, [])

    def test_explicit_next_episode_intent_does_not_replay(self) -> None:
        stack, start = self.boundary()
        with (
            stack,
            self.assertRaisesRegex(self.host.MediaError, "no_unwatched_episode"),
        ):
            self.play(id=7, next_episode=True)
        start.assert_not_called()
        self.assertEqual(self.opened, [])

    def test_ambiguous_directory_still_requires_an_exact_file(self) -> None:
        for item in self.catalog.state["items"].values():
            item["ambiguous"] = True
        stack, start = self.boundary()
        with stack, self.assertRaisesRegex(self.host.MediaError, "no_completed_media"):
            self.play()
        start.assert_not_called()
        self.assertEqual(self.opened, [])
