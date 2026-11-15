"""Record new file completion separately from a torrent's old doneDate."""

# Existing test discovery uses unittest and nonpackage sibling imports.
# ruff: noqa: PT009, INP001
from __future__ import annotations

import copy
import importlib.util
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"


class BatchCompletionTimeTests(unittest.TestCase):
    """A later selective batch must become the latest downloaded show."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "batch_completion_media", ROOT / "scripts/host/ha_kodi_media.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture media module unavailable"
            raise RuntimeError(message)
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-batch-completion-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "torrents",
            minimum_size=1,
        )

    def torrent(
        self, digest: str, title: str, done_at: int, completed: list[bool]
    ) -> dict[str, Any]:
        files, stats = [], []
        for index, complete in enumerate(completed):
            relative = f"{title}/{title}.S01E{index + 1:02d}.mkv"
            path = self.download / relative
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"x" * 128)
            files.append(
                {
                    "name": relative,
                    "length": 128,
                    "bytesCompleted": 128 if complete else 0,
                }
            )
            stats.append({"wanted": True, "bytesCompleted": 128 if complete else 0})
        self.catalog.register_source({"hash": digest, "media_type": "series"})
        return {
            "id": 7 if digest == "a" * 40 else 8,
            "hashString": digest,
            "name": title,
            "downloadDir": str(self.download),
            "_daemon_epoch": EPOCH,
            "_rpc_session": "fixture-session",
            "addedDate": 10,
            "doneDate": done_at,
            "status": 6,
            "files": files,
            "fileStats": stats,
        }

    def asset(self, torrent: dict[str, Any], index: int) -> dict[str, Any]:
        digest = torrent["hashString"]
        key = self.catalog.state["torrents"][digest]["file_keys"][str(index)]
        return self.catalog.state["items"][key]["assets"][f"{digest}:{index}"]

    def test_later_batch_becomes_most_recent_completed_show(self) -> None:
        earlier = self.torrent("a" * 40, "Earlier", 100, [True, False])
        neighbour = self.torrent("b" * 40, "Neighbour", 150, [True])
        self.catalog.ingest([earlier, neighbour], now=150)
        self.assertEqual(self.catalog.select("series")["torrent_hash"], "b" * 40)
        later = copy.deepcopy(earlier)
        later["files"][1]["bytesCompleted"] = 128
        later["fileStats"][1]["bytesCompleted"] = 128
        self.catalog.ingest([later, neighbour], now=200)
        self.assertEqual(self.asset(later, 1)["completed_at"], 200)
        self.assertEqual(self.asset(later, 0)["completed_at"], 100)
        self.assertEqual(self.catalog.select("series")["torrent_hash"], "a" * 40)

    def test_first_observation_of_complete_files_keeps_historical_done_date(
        self,
    ) -> None:
        torrent = self.torrent("a" * 40, "FirstSeen", 100, [True])
        self.catalog.ingest([torrent], now=200)
        self.assertEqual(self.asset(torrent, 0)["completed_at"], 100)

    def test_restore_after_missing_file_keeps_existing_completion(self) -> None:
        torrent = self.torrent("a" * 40, "Restored", 100, [True])
        self.catalog.ingest([torrent], now=100)
        path = self.download / torrent["files"][0]["name"]
        path.unlink()
        self.catalog.ingest([torrent], now=150)
        path.write_bytes(b"x" * 128)
        self.catalog.ingest([torrent], now=200)
        self.assertEqual(self.asset(torrent, 0)["completed_at"], 100)

    def test_complete_rpc_bytes_but_missing_mount_is_not_an_incomplete_transition(
        self,
    ) -> None:
        torrent = self.torrent("a" * 40, "Offline", 100, [True])
        path = self.download / torrent["files"][0]["name"]
        path.unlink()
        self.catalog.ingest([torrent], now=150)
        self.assertFalse(self.asset(torrent, 0)["known_incomplete"])
        path.write_bytes(b"x" * 128)
        self.catalog.ingest([torrent], now=200)
        self.assertEqual(self.asset(torrent, 0)["completed_at"], 100)

    def test_reverification_does_not_rewrite_a_retained_completion(self) -> None:
        torrent = self.torrent("a" * 40, "Recheck", 100, [True])
        self.catalog.ingest([torrent], now=100)
        pending = copy.deepcopy(torrent)
        pending["fileStats"][0]["bytesCompleted"] = 0
        self.catalog.ingest([pending], now=150)
        self.catalog.ingest([torrent], now=200)
        self.assertEqual(self.asset(torrent, 0)["completed_at"], 100)
