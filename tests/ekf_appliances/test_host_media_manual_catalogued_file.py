"""Explicit file playback must revalidate completion without automatic guessing."""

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
EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"


class CataloguedManualFileTests(unittest.TestCase):
    """Drive real manual and exact bridge routes with all physical I/O mocked."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "catalogued_manual_host", ROOT / "scripts/host/ha-host-actions.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture host module unavailable"
            raise RuntimeError(message)
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-manual-catalogued-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.download = self.root / "downloads"
        self.file = self.download / "Show" / "Finale.mkv"
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b"x" * 128)
        self.catalog = self.host._media_module.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "torrents",
            minimum_size=1,
        )
        self.catalog.register_source({"hash": DIGEST, "media_type": "series"})
        self.torrent: dict[str, Any] = {
            "id": 7,
            "hashString": DIGEST,
            "name": "Show",
            "downloadDir": str(self.download),
            "addedDate": 10,
            "doneDate": 100,
            "_daemon_epoch": EPOCH,
            "_rpc_session": "fixture-session",
            "status": 6,
            "files": [
                {"name": "Show/Finale.mkv", "length": 128, "bytesCompleted": 128}
            ],
            "fileStats": [{"wanted": True, "bytesCompleted": 128}],
        }
        self.catalog.ingest([self.torrent], now=100)
        self.key = self.catalog.state["torrents"][DIGEST]["file_keys"]["0"]
        self.asset = self.catalog.state["items"][self.key]["assets"][DIGEST + ":0"]
        self.controller = Mock(catalog=self.catalog)
        self.controller.refresh_for_playback.side_effect = self.refresh
        self.opened: list[str] = []

    def refresh(self, _deadline: float) -> None:
        self.catalog.ingest([self.torrent], now=200)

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
        patches = {
            "KODI_MEDIA_ENABLED": True,
            "_media_controller": Mock(return_value=self.controller),
            "_new_power_guard": Mock(return_value=Mock(expected_revision="fixture")),
            "ensure_kodi_library_setup": Mock(return_value={}),
            "start_kodi": start,
            "wait_for_kodi_jsonrpc": Mock(return_value={}),
            "_media_rpc": Mock(side_effect=self.rpc),
        }
        for name, value in patches.items():
            stack.enter_context(patch.object(self.host, name, value))
        return stack, start

    def play(self) -> dict[str, Any]:
        return self.host.kodi_play_path(
            {"path": str(self.file), "media_type": "series"}
        )

    def test_completed_catalogued_ambiguous_file_plays_exact_path(self) -> None:
        self.assertTrue(self.catalog.state["items"][self.key]["ambiguous"])
        self.assertFalse(self.asset["manual_local"])
        self.assertFalse(Path(self.asset["library_path"]).exists())
        stack, _start = self.boundary()
        with stack:
            result = self.play()
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(self.opened, [str(self.file)])
        self.assertEqual(result["selection"]["asset_id"], DIGEST + ":0")
        self.assertFalse(self.asset["manual_local"])
        self.assertFalse(Path(self.asset["library_path"]).exists())
        self.controller.add_local.assert_not_called()

    def test_automatic_selection_keeps_ambiguous_file_excluded(self) -> None:
        with self.assertRaisesRegex(self.host.MediaError, "no_completed_media"):
            self.catalog.select("series")
        stack, start = self.boundary()
        with stack, self.assertRaises(self.host.MediaError):
            self.host.kodi_media_play(
                {
                    "content_key": self.key,
                    "torrent_hash": DIGEST,
                    "asset_id": DIGEST + ":0",
                    "expected_power_intent_revision": "fixture",
                    "allow_ambiguous_local": True,
                }
            )
        self.assertEqual(self.opened, [])
        start.assert_not_called()

    def test_full_size_preallocation_is_not_complete(self) -> None:
        self.torrent["fileStats"][0]["bytesCompleted"] = 0
        self.catalog.ingest([self.torrent], now=200)
        self.assertEqual(self.file.stat().st_size, 128)
        stack, start = self.boundary()
        with stack, self.assertRaises(self.host.MediaError):
            self.play()
        self.assertEqual(self.opened, [])
        start.assert_not_called()

    def test_final_refresh_must_keep_the_same_asset_complete(self) -> None:
        def become_incomplete(deadline: float) -> None:
            self.torrent["fileStats"][0]["bytesCompleted"] = 0
            self.refresh(deadline)

        self.controller.refresh_for_playback.side_effect = become_incomplete
        stack, start = self.boundary()
        with (
            stack,
            self.assertRaisesRegex(self.host.MediaError, "media_file_unavailable"),
        ):
            self.play()
        start.assert_called_once()
        self.assertEqual(self.opened, [])

    def test_manual_selection_does_not_change_catalogue_permissions(self) -> None:
        before = copy.deepcopy(self.catalog.state)
        selected = self.catalog.select_manual_file(self.file)
        self.assertEqual(selected["source_path"], str(self.file))
        self.assertEqual(self.catalog.state, before)
        with self.assertRaisesRegex(self.host.MediaError, "no_completed_media"):
            self.catalog.select("series")
