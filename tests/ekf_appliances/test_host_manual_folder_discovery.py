"""Discover new manual files without promoting known incomplete torrent paths."""

# Preserve nonpackage unittest discovery and actual unittest assertions.
# ruff: noqa: PT009, PT027, INP001
from __future__ import annotations

import copy
import importlib.util
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
DIGEST = "a" * 40
EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"


class ManualFolderDiscoveryTests(unittest.TestCase):
    """Exercise the real bridge, controller and durable catalogue in one scope."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "manual_folder_discovery", ROOT / "scripts/host/ha-host-actions.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture_host_unavailable"
            raise RuntimeError(message)
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-manual-folder-discovery-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.catalog = self.host._media_module.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "metainfo",
            minimum_size=1,
        )
        self.rows: list[dict[str, Any]] = []
        self.opened: list[str] = []
        self.controller = self.host._media_module.MediaController(
            self.catalog,
            self.host._media_module.MediaServices(
                self.forbidden,
                self.forbidden,
                lambda: copy.deepcopy(self.rows),
                lambda: True,
                lambda *_args, **_kwargs: None,
            ),
        )

    @staticmethod
    def forbidden(*_args: object, **_kwargs: object) -> None:
        """Prevent native scans, progress imports and download mutations."""
        message = "unexpected_native_controller_call"
        raise AssertionError(message)

    def rpc(self, method: str, params: dict[str, Any]) -> Any:
        """Supply only the bounded manual playback confirmation."""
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
            "MIN_VIDEO_SIZE": 1,
            "_media_controller": Mock(return_value=self.controller),
            "_new_power_guard": Mock(return_value=Mock(expected_revision="fixture")),
            "ensure_kodi_library_setup": Mock(return_value={}),
            "start_kodi": start,
            "wait_for_kodi_jsonrpc": Mock(return_value={}),
            "_media_rpc": Mock(side_effect=self.rpc),
        }
        for name, value in values.items():
            stack.enter_context(patch.object(self.host, name, value))
        return stack, start

    def file(self, name: str) -> Path:
        """Create an ordinary local candidate with deterministic bytes."""
        path = self.download / name
        path.write_bytes(b"x" * 128)
        return path

    def incomplete(self, path: Path) -> dict[str, Any]:
        """Record a preallocated file as incomplete using actual ingestion."""
        row = {
            "id": 7,
            "_daemon_epoch": EPOCH,
            "_rpc_session": "fixture-session",
            "hashString": DIGEST,
            "name": path.stem,
            "downloadDir": str(self.download),
            "addedDate": 10,
            "doneDate": 0,
            "status": 4,
            "files": [{"name": path.name, "length": 128, "bytesCompleted": 0}],
            "fileStats": [{"wanted": True, "bytesCompleted": 0}],
        }
        self.catalog.register_source({"hash": DIGEST, "media_type": "movies"})
        self.rows[:] = [row]
        self.catalog.ingest(self.rows, now=100)
        return row

    def play(self, **extra: Any) -> dict[str, Any]:
        return self.host.kodi_play_path({"path": str(self.download), **extra})

    def test_new_file_is_discovered_after_previous_manual_file_was_deleted(
        self,
    ) -> None:
        old = self.file("Old.2020.mkv")
        stack, _start = self.boundary()
        with stack:
            first = self.play()
            old_key = first["selection"]["content_key"]
            self.catalog.progress(old_key, position=731, total=2400, now=100)
            old.unlink()
            new = self.file("New.2021.mkv")
            second = self.play()
            third = self.play()
        self.assertEqual(second["kodi"], "playing")
        self.assertEqual(Path(second["selection"]["source_path"]), new)
        self.assertEqual(
            third["selection"]["asset_id"], second["selection"]["asset_id"]
        )
        self.assertNotEqual(second["selection"]["content_key"], old_key)
        saved = json.loads(self.catalog.path.read_text())
        self.assertEqual(saved["items"][old_key]["progress"]["position"], 731)
        self.assertTrue(
            all(not value["managed_queue"] for value in saved["sources"].values())
        )
        self.assertEqual(len(self.opened), 3)

    def test_discovery_excludes_preallocated_incomplete_path(self) -> None:
        pending = self.file("Pending.2020.mkv")
        self.incomplete(pending)
        pending_key = self.catalog.find_path(pending)
        new = self.file("New.2021.mkv")
        stack, _start = self.boundary()
        with stack:
            result = self.play()
        self.assertEqual(Path(result["selection"]["source_path"]), new)
        item = self.catalog.state["items"][pending_key]
        self.assertEqual(list(item["assets"]), [DIGEST + ":0"])
        self.assertTrue(item["assets"][DIGEST + ":0"]["known_incomplete"])
        self.assertFalse(item["assets"][DIGEST + ":0"]["available"])
        self.assertFalse(
            self.catalog.state["sources"][DIGEST].get("managed_queue", False)
        )

    def test_only_known_incomplete_paths_cannot_be_promoted_by_folder_discovery(
        self,
    ) -> None:
        pending = self.file("Pending.2020.mkv")
        self.incomplete(pending)
        before = copy.deepcopy(self.catalog.state)
        stack, start = self.boundary()
        with stack, self.assertRaisesRegex(self.host.MediaError, "no_completed_media"):
            self.play()
        self.assertEqual(self.catalog.state["items"], before["items"])
        self.assertEqual(self.catalog.state["sources"], before["sources"])
        self.assertEqual(self.opened, [])
        start.assert_not_called()

    def test_exact_torrent_scope_does_not_discover_unrelated_local_movie(self) -> None:
        self.incomplete(self.file("Pending.2020.mkv"))
        self.file("New.2021.mkv")
        before = copy.deepcopy(self.catalog.state["sources"])
        stack, start = self.boundary()
        with stack, self.assertRaisesRegex(self.host.MediaError, "no_completed_media"):
            self.play(torrent_hash=DIGEST)
        self.assertEqual(self.catalog.state["sources"], before)
        self.assertEqual(self.opened, [])
        start.assert_not_called()

    def test_new_native_claim_before_registration_is_rechecked_under_writer_lock(
        self,
    ) -> None:
        candidate = self.file("New.2021.mkv")
        add_local = self.controller.add_local

        def register(
            paths: list[Path], kind: str, *, deadline: float
        ) -> dict[str, Any]:
            self.incomplete(candidate)
            return add_local(paths, kind, deadline=deadline)

        stack, start = self.boundary()
        with (
            stack,
            patch.object(self.controller, "add_local", side_effect=register),
            self.assertRaisesRegex(self.host.MediaError, "no_completed_media"),
        ):
            self.play()
        item = self.catalog.state["items"][self.catalog.find_path(candidate)]
        self.assertEqual(list(item["assets"]), [DIGEST + ":0"])
        self.assertTrue(item["assets"][DIGEST + ":0"]["known_incomplete"])
        self.assertEqual(list(self.catalog.state["sources"]), [DIGEST])
        self.assertEqual(self.opened, [])
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
