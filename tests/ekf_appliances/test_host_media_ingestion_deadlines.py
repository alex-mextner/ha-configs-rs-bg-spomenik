"""Stop timed ingestion between operations and persist completed partial work."""

# Keep standalone unittest discovery and concrete exception/assertion contexts.
# ruff: noqa: INP001, PT009, PT027
from __future__ import annotations

import copy
import importlib.util
import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


class IngestionDeadlineTests(unittest.TestCase):
    """Exercise real controller ingestion with deterministic filesystem cost."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "media_ingestion_deadlines", ROOT / "scripts/host/ha_kodi_media.py"
        )
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-ingestion-deadline-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "torrents",
            minimum_size=1,
        )
        self.rows: list[dict[str, Any]] = []
        self.audits: list[tuple[str, dict[str, Any]]] = []
        self.controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                self.forbidden,
                self.forbidden,
                lambda: copy.deepcopy(self.rows),
                lambda: False,
                self.audit,
            ),
        )
        self.addCleanup(self.controller.close)
        self.controller.import_file_history(
            [
                {
                    "file": str(self.root / "Retained.mkv"),
                    "playcount": 1,
                    "lastplayed": "2020-01-01 10:00:00",
                    "resume": {"position": 731, "total": 900},
                }
            ]
        )
        self.history = next(iter(self.catalog.state["items"]))
        self.audits.clear()
        self.clock = 0.0
        clock = patch.object(
            self.media.time, "monotonic", side_effect=lambda: self.clock
        )
        clock.start()
        self.addCleanup(clock.stop)

    @staticmethod
    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        message = "unexpected_native_or_queue_operation"
        raise AssertionError(message)

    def audit(self, event: str, **values: Any) -> None:
        self.audits.append((event, values))

    def torrent(
        self, count: int, *, number: int = 1, kind: str = "series"
    ) -> dict[str, Any]:
        digest = f"{number:040x}"
        files = []
        for index in range(count):
            name = (
                f"Show.S01E{index + 1:02}.mkv"
                if kind == "series"
                else f"Film.{index:02}.2020.mkv"
            )
            path = self.download / name
            path.write_bytes(b"x" * 32)
            files.append({"name": name, "length": 32, "bytesCompleted": 32})
        self.catalog.register_source({"hash": digest, "media_type": kind})
        return {
            "hashString": digest,
            "id": number,
            "addedDate": 100,
            "name": "Show.S01" if kind == "series" else "Film.2020",
            "downloadDir": str(self.download),
            "status": 6,
            "doneDate": 200,
            "files": files,
            "fileStats": [{"wanted": True, "bytesCompleted": 32} for _ in files],
        }

    def assert_released_and_saved(self) -> None:
        acquired = []

        def take_locks() -> None:
            for lock in (self.controller.lock, self.catalog.lock):
                success = lock.acquire(blocking=False)
                acquired.append(success)
                if success:
                    lock.release()

        worker = threading.Thread(target=take_locks)
        worker.start()
        worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(acquired, [True, True])
        self.assertEqual(json.loads(self.catalog.path.read_text()), self.catalog.state)
        progress = self.catalog.state["items"][self.history]["progress"]
        self.assertEqual(progress["playcount"], 1)
        self.assertEqual(progress["position"], 731)
        self.assertFalse(
            any(name == "media_catalogue" for name, _values in self.audits)
        )

    def test_single_large_torrent_stops_and_persists_completed_files(self) -> None:
        self.rows = [self.torrent(60)]
        calls = []
        ingest_file = self.catalog._ingest_file

        def costed_file(*args: Any, **kwargs: Any) -> tuple[int, str | None]:
            result = ingest_file(*args, **kwargs)
            calls.append(args[3])
            self.clock += 1
            return result

        with (
            patch.object(self.catalog, "_ingest_file", side_effect=costed_file),
            self.assertRaisesRegex(self.media.MediaError, "playback_deadline_exceeded"),
        ):
            self.controller.refresh_for_playback(3.5)
        self.assertEqual(calls, [0, 1, 2, 3])
        record = self.catalog.state["torrents"][self.rows[0]["hashString"]]
        self.assertEqual(set(record["file_keys"]), {"0", "1", "2", "3"})
        self.assertEqual(self.catalog.state["pending_scan"], ["Series"])
        self.assertEqual(self.catalog.state["scan_revision"], 1)
        self.assert_released_and_saved()
        result = self.controller.refresh_for_playback(self.clock + 100)
        self.assertEqual(result["catalogue"], "ready")
        self.assertEqual(
            len(
                self.catalog.state["torrents"][self.rows[0]["hashString"]]["file_keys"]
            ),
            60,
        )
        self.assertNotIn("_ingest_deadline", self.rows[0])

    def test_restored_assets_stop_and_flush_scan_roots(self) -> None:
        row = self.torrent(20)
        self.catalog.ingest([row], now=200)
        for item in self.catalog.state["items"].values():
            for asset in item["assets"].values():
                asset["available"] = False
        self.catalog.state["pending_scan"] = []
        revision = self.catalog.state["scan_revision"]
        self.catalog.save()
        calls = []
        available = self.media._asset_available

        def costed_available(asset: dict[str, Any]) -> bool:
            result = available(asset)
            if asset.get("torrent_hash"):
                calls.append(asset["file_index"])
                self.clock += 1
            return result

        with (
            patch.object(self.media, "_asset_available", side_effect=costed_available),
            self.assertRaisesRegex(self.media.MediaError, "playback_deadline_exceeded"),
        ):
            self.controller.refresh_for_playback(3.5)
        self.assertEqual(len(calls), 4)
        self.assertEqual(self.catalog.state["pending_scan"], ["Series"])
        self.assertEqual(self.catalog.state["scan_revision"], revision + 1)
        self.assert_released_and_saved()

    def test_many_archive_checks_share_the_playback_budget(self) -> None:
        self.rows = [self.torrent(0, number=number) for number in range(1, 21)]
        calls = []
        archive = self.catalog._archive

        def costed_archive(*args: Any, **kwargs: Any) -> str:
            result = archive(*args, **kwargs)
            calls.append(args[1])
            self.clock += 1
            return result

        with (
            patch.object(self.catalog, "_archive", side_effect=costed_archive),
            self.assertRaisesRegex(self.media.MediaError, "playback_deadline_exceeded"),
        ):
            self.controller.refresh_for_playback(3.5)
        self.assertEqual(len(calls), 4)
        self.assertEqual(set(self.catalog.state["torrents"]), set(calls))
        self.assert_released_and_saved()

    def test_archive_candidates_stop_before_next_validation(self) -> None:
        row = self.torrent(0)
        self.catalog.torrent_directory.mkdir()
        supplied = self.catalog.torrent_directory / "provided.torrent"
        supplied.write_bytes(b"invalid local fixture")
        row["torrentFile"] = str(supplied)
        self.rows = [row]
        calls = []
        validate = self.media._valid_metainfo_file

        def costed_validation(*args: Any) -> bool:
            result = validate(*args)
            calls.append(str(args[0]))
            self.clock += 1
            return result

        with (
            patch.object(
                self.media, "_valid_metainfo_file", side_effect=costed_validation
            ),
            self.assertRaisesRegex(self.media.MediaError, "playback_deadline_exceeded"),
        ):
            self.controller.refresh_for_playback(1.5)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.catalog.state["torrents"], {})
        self.assert_released_and_saved()

    def test_primary_movie_candidate_scan_respects_the_same_deadline(self) -> None:
        self.rows = [self.torrent(60, kind="movies")]
        calls = []
        media_path = self.catalog._media_path

        def costed_path(*args: Any) -> Path | None:
            result = media_path(*args)
            calls.append(args[1]["name"])
            self.clock += 1
            return result

        with (
            patch.object(self.catalog, "_media_path", side_effect=costed_path),
            self.assertRaisesRegex(self.media.MediaError, "playback_deadline_exceeded"),
        ):
            self.controller.refresh_for_playback(3.5)
        self.assertEqual(len(calls), 4)
        self.assertEqual(set(self.catalog.state["items"]), {self.history})
        self.assert_released_and_saved()


if __name__ == "__main__":
    unittest.main()
