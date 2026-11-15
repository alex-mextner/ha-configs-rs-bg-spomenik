# Preserve the repository's standalone unittest/importlib discovery.
# ruff: noqa: INP001, PT009, PT027
"""Keep episode and movie identities separate at metadata parsing boundaries."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


class MediaParserBoundaryTests(unittest.TestCase):
    """Exercise real catalogue ingestion without network or native services."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "media_parser_boundary_test", ROOT / "scripts/host/ha_kodi_media.py"
        )
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-parser-boundary-")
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

    def torrent(
        self, digest: str, name: str, relatives: list[str], kind: str = "series"
    ) -> dict[str, Any]:
        files = []
        for relative in relatives:
            path = self.download / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture-video")
            files.append({"name": relative, "length": 13, "bytesCompleted": 13})
        self.catalog.register_source({"hash": digest, "media_type": kind})
        return {
            "hashString": digest,
            "name": name,
            "downloadDir": str(self.download),
            "files": files,
            "fileStats": [{"wanted": True, "bytesCompleted": 13} for _ in files],
            "status": 6,
            "doneDate": 100,
        }

    def rows(self, torrent: dict[str, Any]) -> list[dict[str, Any]]:
        record = self.catalog.state["torrents"][torrent["hashString"]]
        return [
            self.catalog.state["items"][key] for key in record["file_keys"].values()
        ]

    def test_combined_context_keeps_unnumbered_files_ambiguous_and_separate(
        self,
    ) -> None:
        for index, folder in enumerate(("Show.S01E01.S01E02", "Show.S01E01.E02")):
            with self.subTest(folder=folder):
                torrent = self.torrent(
                    str(index + 1) * 40,
                    folder,
                    [folder + "/partA.mkv", folder + "/partB.mkv"],
                )
                self.catalog.ingest([torrent], now=100)
                first, second = self.rows(torrent)
                self.assertNotEqual(first["content_key"], second["content_key"])
                self.assertTrue(first["ambiguous"])
                self.assertTrue(second["ambiguous"])
                self.catalog.progress(
                    first["content_key"], position=31, total=100, now=101
                )
                self.assertEqual(
                    self.catalog.state["items"][first["content_key"]]["progress"][
                        "position"
                    ],
                    31,
                )
                self.assertEqual(second["progress"].get("position", 0), 0)
                with self.assertRaisesRegex(
                    self.media.MediaError, "no_completed_media"
                ):
                    self.catalog.select("series", torrent_hash=torrent["hashString"])

    def test_numbered_children_override_a_combined_single_season_context(self) -> None:
        for index, folder in enumerate(
            (
                "Show.S01E01.S01E03",
                "Show.S01E01.E03",
                "Show.1x01.1x03",
            )
        ):
            with self.subTest(folder=folder):
                torrent = self.torrent(
                    str(index + 3) * 40,
                    folder,
                    [folder + "/01.mkv", folder + "/03.mkv"],
                )
                self.catalog.ingest([torrent], now=100)
                rows = self.rows(torrent)
                self.assertEqual(
                    [(row["season"], row["episode"]) for row in rows], [(1, 1), (1, 3)]
                )
                self.assertNotEqual(rows[0]["content_key"], rows[1]["content_key"])

    def test_cross_season_context_cannot_assign_a_bare_child_number(self) -> None:
        self.assertIsNone(self.media._episode("Show.S01E01.S02E02/01.mkv", "Pack"))
        self.assertIsNone(self.media._episode("Show.S01E01-S02E02/01.mkv", "Pack"))
        self.assertEqual(
            self.media._episode("Show.S01E01.S02E02/Show.S03E04.mkv", "Pack"),
            (3, 4),
        )
        self.assertEqual(
            self.media._episode("Show.S01E01.S02E02/Season 3/01.mkv", "Pack"),
            (3, 1),
        )

    def test_single_episode_and_single_season_context_remain_supported(self) -> None:
        self.assertEqual(self.media._episode("Show.S01E02/part.mkv", "Pack"), (1, 2))
        self.assertEqual(self.media._episode("Show/Season 2/03.mkv", "Pack"), (2, 3))
        self.assertEqual(self.media._episode("Show.S01E01-E03/02.mkv", "Pack"), (1, 2))
        self.assertIsNone(self.media._episode("Show/Season 1-2/03.mkv", "Pack"))

    def test_blank_movie_nfo_titles_use_distinct_release_fallbacks(self) -> None:
        torrents = []
        for digest, title in (("a" * 40, "Alpha"), ("b" * 40, "Beta")):
            relative = title + ".2020.mkv"
            torrent = self.torrent(digest, title + ".2020", [relative], "movies")
            (self.download / relative).with_suffix(".nfo").write_text(
                "<movie><title> \t </title><year>2020</year></movie>"
            )
            torrents.append(torrent)
        self.catalog.ingest(torrents, now=100)
        first = self.rows(torrents[0])[0]
        second = self.rows(torrents[1])[0]
        self.assertNotEqual(first["content_key"], second["content_key"])
        self.assertIn("Alpha", first["title"])
        self.assertIn("Beta", second["title"])
        self.catalog.progress(first["content_key"], position=31, total=100, now=101)
        self.assertEqual(
            self.catalog.state["items"][first["content_key"]]["progress"]["position"],
            31,
        )
        self.assertEqual(second["progress"].get("position", 0), 0)

    def test_empty_normalized_names_are_not_identity_fingerprints(self) -> None:
        for item in (
            {"media_type": "movies", "title": " \t ", "year": 2020},
            {"media_type": "movies", "title": "!!!", "year": 2020},
            {
                "media_type": "series",
                "title": "Pilot",
                "show_title": " \t ",
                "season": 1,
                "episode": 1,
            },
        ):
            with self.subTest(item=item):
                self.assertIsNone(self.media._identity.identity_fingerprint(item))

    def test_alternate_episode_tokens_share_one_show_identity(self) -> None:
        first = self.torrent(
            "c" * 40, "Show.1x01.1080p", ["Show.1x01.1080p/Show.1x01.mkv"]
        )
        second = self.torrent(
            "d" * 40, "Show.1x02.1080p", ["Show.1x02.1080p/Show.1x02.mkv"]
        )
        self.catalog.ingest([first, second], now=100)
        one, two = self.rows(first)[0], self.rows(second)[0]
        self.assertEqual(one["show_title"], "Show")
        self.assertEqual(two["show_title"], "Show")
        self.assertEqual(one["show_key"], two["show_key"])
        self.assertEqual((one["episode"], two["episode"]), (1, 2))

    def test_local_release_folders_keep_distinct_show_history(self) -> None:
        paths = []
        for title in ("Alpha", "Beta"):
            path = (
                self.download
                / (title + ".Show.S01.1080p")
                / (title + ".Show.S01E01.mkv")
            )
            path.parent.mkdir(parents=True)
            path.write_bytes(b"fixture-video")
            paths.append(path)
        self.catalog.add_local(paths, "series")
        first = self.catalog.state["items"][self.catalog.find_path(paths[0])]
        second = self.catalog.state["items"][self.catalog.find_path(paths[1])]
        self.assertEqual(
            (first["show_title"], second["show_title"]), ("Alpha Show", "Beta Show")
        )
        self.assertNotEqual(first["content_key"], second["content_key"])
        self.catalog.progress(first["content_key"], position=31, total=100, now=101)
        self.assertEqual(
            self.catalog.state["items"][first["content_key"]]["progress"]["position"],
            31,
        )
        self.assertEqual(second["progress"].get("position", 0), 0)

    def test_exact_season_labels_still_use_their_parent_show(self) -> None:
        for title, label in (
            ("First", "Season 1"),
            ("Second", "S01"),
            ("Third", "Сезон 1"),
        ):
            with self.subTest(label=label):
                path = self.download / title / label / "Show.S01E01.mkv"
                path.parent.mkdir(parents=True)
                path.write_bytes(b"fixture-video")
                self.catalog.add_local([path], "series")
                row = self.catalog.state["items"][self.catalog.find_path(path)]
                self.assertEqual(row["show_title"], title)
                self.assertEqual((row["season"], row["episode"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
