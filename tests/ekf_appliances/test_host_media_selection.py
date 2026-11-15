# Preserve nonpackage pytest/unittest discovery and real unittest assertions.
# ruff: noqa: PT009, PT027, INP001
"""Exact file selection and movie extras, without live media services."""

import copy
import importlib.util
import os
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


class MediaSelectionTests(unittest.TestCase):
    """Isolated MediaSelectionTests test boundary."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "media_selection_test", ROOT / "scripts/host/ha_kodi_media.py"
        )
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-media-selection-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )

    def movie(
        self,
        *,
        digest="a" * 40,
        feature_done=True,
        bonus_done=True,
        name="Example.2020.1080p",
    ) -> Any:
        rows = [("Interview.mkv", 128, bonus_done), ("Feature.mkv", 2048, feature_done)]
        files, stats = [], []
        for filename, size, complete in rows:
            relative = name + "/" + filename
            path = self.download / relative
            if complete:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x" * size)
            files.append(
                {
                    "name": relative,
                    "length": size,
                    "bytesCompleted": size if complete else 0,
                }
            )
            stats.append({"wanted": True, "bytesCompleted": size if complete else 0})
        self.catalog.register_source({"hash": digest, "media_type": "movies"})
        return {
            "hashString": digest,
            "name": name,
            "downloadDir": str(self.download),
            "files": files,
            "fileStats": stats,
            "status": 4,
            "doneDate": 0,
        }

    def test_interview_has_separate_identity_and_feature_wins_completion_tie(
        self,
    ) -> None:
        torrent = self.movie()
        self.catalog.ingest([torrent], now=100)
        record = self.catalog.state["torrents"]["a" * 40]
        self.assertNotEqual(record["file_keys"]["0"], record["file_keys"]["1"])
        selected = self.catalog.select("movies")
        self.assertTrue(selected["source_path"].endswith("Feature.mkv"))
        self.assertEqual(selected["asset_id"], "a" * 40 + ":1")

    def test_finished_bonus_does_not_make_incomplete_feature_ready(self) -> None:
        self.catalog.ingest([self.movie(feature_done=False)], now=100)
        with self.assertRaisesRegex(self.media.MediaError, "no_completed_media"):
            self.catalog.select("movies")

    def test_late_bonus_cannot_change_the_selected_exact_file(self) -> None:
        torrent = self.movie(bonus_done=False)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("movies")
        path = self.download / torrent["files"][0]["name"]
        path.write_bytes(b"x" * 128)
        torrent["fileStats"][0]["bytesCompleted"] = 128
        self.catalog.ingest([torrent], now=200)
        exact = self.catalog.select_exact(
            selected["content_key"], selected["torrent_hash"], selected["asset_id"]
        )
        self.assertEqual(exact["source_path"], selected["source_path"])
        self.assertEqual(
            self.catalog.select("movies")["asset_id"], selected["asset_id"]
        )

    def test_missing_selected_file_does_not_substitute_another_encode(self) -> None:
        first = self.movie(name="Example.2020.720p")
        self.catalog.ingest([first], now=100)
        selected = self.catalog.select("movies")
        second = self.movie(digest="b" * 40, name="Example.2020.1080p")
        self.catalog.ingest([first, second], now=200)
        Path(selected["source_path"]).unlink()
        with self.assertRaisesRegex(self.media.MediaError, "media_file_unavailable"):
            self.catalog.select_exact(
                selected["content_key"], selected["torrent_hash"], selected["asset_id"]
            )
        self.assertEqual(self.catalog.select("movies")["torrent_hash"], "b" * 40)

    def test_wrong_asset_id_is_not_a_request_for_the_latest_variant(self) -> None:
        self.catalog.ingest([self.movie()], now=100)
        selected = self.catalog.select("movies")
        with self.assertRaisesRegex(self.media.MediaError, "media_file_unavailable"):
            self.catalog.select_exact(
                selected["content_key"], selected["torrent_hash"], "a" * 40 + ":0"
            )

    def test_explicit_local_bonus_file_remains_manually_selectable(self) -> None:
        torrent = self.movie()
        self.catalog.ingest([torrent], now=100)
        path = self.download / torrent["files"][0]["name"]
        selected = self.catalog.select("auto", root=path)
        self.assertEqual(selected["source_path"], str(path))
        self.assertFalse(selected["automatic_select"])

    def test_title_matching_trailer_never_outranks_the_feature(self) -> None:
        torrent = self.movie()
        relative = torrent["name"] + "/" + torrent["name"] + ".trailer.mkv"
        original = self.download / torrent["files"][0]["name"]
        original.rename(self.download / relative)
        torrent["files"][0]["name"] = relative
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("movies")
        self.assertTrue(selected["source_path"].endswith("Feature.mkv"))
        self.assertEqual(selected["asset_id"], "a" * 40 + ":1")

    def test_utf8_library_and_nfo_names_fit_the_filesystem(self) -> None:
        torrent = self.movie()
        filename = "界" * 83 + ".ts"
        source = self.download / torrent["name"] / filename
        original = self.download / torrent["files"][1]["name"]
        original.rename(source)
        torrent["files"][1]["name"] = str(source.relative_to(self.download))
        self.assertLessEqual(len(os.fsencode(filename)), 255)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("movies")
        library = Path(selected["library_path"])
        sidecar = library.with_suffix(".nfo")
        self.assertEqual(selected["source_path"], str(source))
        self.assertTrue(library.is_file())
        self.assertTrue(sidecar.is_file())
        self.assertLessEqual(len(os.fsencode(library.name)), 255)
        self.assertLessEqual(len(os.fsencode(sidecar.name)), 255)
        self.assertIn("[aaaaaaaa-0001]", library.stem)

    def test_nfo_lastplayed_matches_native_local_midnight_date(self) -> None:
        self.catalog.ingest([self.movie()], now=100)
        selected = self.catalog.select("movies")
        timestamp = datetime(2026, 11, 13, 23, 30, tzinfo=UTC).timestamp()
        try:
            with patch.dict(os.environ, {"TZ": "CET-1CEST,M3.5.0,M10.5.0/3"}):
                time.tzset()
                self.catalog.progress(
                    selected["content_key"], position=10, total=100, now=timestamp
                )
                sidecar = Path(selected["library_path"]).with_suffix(".nfo")
                metadata = self.media.parse_nfo(sidecar.read_bytes())
                self.assertEqual(metadata.findtext("lastplayed"), "2026-11-14 00:30:00")
        finally:
            time.tzset()

    def test_bonus_word_in_the_actual_movie_title_is_preserved(self) -> None:
        torrent = self.movie(name="The.Extra.2020.1080p")
        relative = torrent["name"] + "/The.Extra.mkv"
        (self.download / torrent["files"][1]["name"]).rename(self.download / relative)
        torrent["files"][1]["name"] = relative
        self.catalog.ingest([torrent], now=100)
        self.assertEqual(self.catalog.select("movies")["asset_id"], "a" * 40 + ":1")

    def movie_pack(self, count: int) -> dict:
        torrent = self.movie()
        for index in range(2, count):
            relative = torrent["name"] + f"/Clip{index:02d}.mkv"
            (self.download / relative).write_bytes(b"x" * 8)
            torrent["files"].append(
                {"name": relative, "length": 8, "bytesCompleted": 8}
            )
            torrent["fileStats"].append({"wanted": True, "bytesCompleted": 8})
        return torrent

    def test_movie_ingestion_validates_paths_linearly(self) -> None:
        for count in (8, 16):
            with self.subTest(files=count):
                torrent = self.movie_pack(count)
                original = copy.deepcopy(torrent)
                with patch.object(
                    self.catalog, "_media_path", wraps=self.catalog._media_path
                ) as paths:
                    result = self.catalog.ingest([torrent], now=100)
                self.assertEqual(result["errors"], [])
                self.assertEqual(
                    self.catalog.select("movies")["asset_id"], "a" * 40 + ":1"
                )
                self.assertEqual(torrent, original)
                self.assertLessEqual(paths.call_count, 2 * count)

    def test_primary_decision_is_fresh_for_each_snapshot(self) -> None:
        torrent = self.movie_pack(8)
        torrent["_primary_movie_file"] = torrent["files"][0]["name"]
        original = copy.deepcopy(torrent)
        self.catalog.ingest([torrent], now=100)
        self.assertEqual(self.catalog.select("movies")["asset_id"], "a" * 40 + ":1")
        self.assertEqual(torrent, original)
        replacement = torrent["files"][2]
        replacement.update(length=4096, bytesCompleted=4096)
        torrent["fileStats"][2]["bytesCompleted"] = 4096
        (self.download / replacement["name"]).write_bytes(b"x" * 4096)
        changed = copy.deepcopy(torrent)
        result = self.catalog.ingest([torrent], now=200)
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.catalog.select("movies")["asset_id"], "a" * 40 + ":2")
        self.assertEqual(torrent, changed)
        self.assertNotIn(
            "_primary_movie_file", self.catalog.state["torrents"]["a" * 40]
        )


if __name__ == "__main__":
    unittest.main()
