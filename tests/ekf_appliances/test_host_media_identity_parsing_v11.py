"""Keep combined episode ambiguity and equivalent movie fallback identities."""

# Retain standalone discovery and real unittest assertions.
# ruff: noqa: INP001, PT009, PT027
from __future__ import annotations

import runpy
import types
import unittest
from pathlib import Path

fixture = types.SimpleNamespace(
    **runpy.run_path(
        str(Path(__file__).with_name("test_host_media_parser_boundaries_v8.py"))
    )
)


class IdentityParsingTests(fixture.MediaParserBoundaryTests):
    """Exercise catalogue ingestion with the inherited parser controls."""

    def test_combined_file_nfo_cannot_merge_single_episode_history(self) -> None:
        """An E01 sidecar cannot turn a multi-episode file into E01 authority."""
        nfo = (
            "<episodedetails><title>Pilot</title><season>1</season><episode>1</episode>"
            '<uniqueid type="tvdb">10</uniqueid></episodedetails>'
        )
        single_name = "Show.S01E01.mkv"
        single = self.torrent("a" * 40, "Show", [single_name])
        (self.download / single_name).with_suffix(".nfo").write_text(nfo)
        self.catalog.ingest([single], now=100)
        original = self.rows(single)[0]
        self.catalog.progress(
            original["content_key"], position=731, total=2400, now=101
        )
        for index, name in enumerate(
            (
                "Show.S01E01-E02.mkv",
                "Show.1x01-02.mkv",
                "Show.S01E01.S01E02.mkv",
                "Show.S01E01/Show.S01E01E02E03.mkv",
                "Show.S01E01/Show.S01E01+E02+E03.mkv",
            )
        ):
            with self.subTest(name=name):
                digest = str(index + 1) * 40
                combined = self.torrent(digest, "Show", [name])
                (self.download / name).with_suffix(".nfo").write_text(nfo)
                self.catalog.register_source(
                    {
                        "hash": digest,
                        "managed_queue": True,
                        "creation_instance": {
                            "id": index + 7,
                            "daemon_epoch": "00000000-0000-4000-8000-000000000001:123:456",
                        },
                    }
                )
                self.catalog.ingest([single, combined], now=102)
                row = self.rows(combined)[0]
                self.assertTrue(row["ambiguous"])
                self.assertNotEqual(row["content_key"], original["content_key"])
                self.assertEqual(row["progress"].get("position", 0), 0)
                self.assertEqual(self.rows(single)[0]["progress"]["position"], 731)
                self.assertEqual(
                    self.catalog.queue_plan(combined, free_bytes=10**12)["status"],
                    "ambiguous_episodes",
                )
                with self.assertRaisesRegex(
                    self.media.MediaError, "no_completed_media"
                ):
                    self.catalog.select("series", torrent_hash=digest)
                self.catalog.ingest([single, combined], now=103)
                self.assertTrue(self.rows(combined)[0]["ambiguous"])

    def test_quality_suffix_does_not_turn_episode_folder_into_range(self) -> None:
        """Keep a numbered child attached to the enclosing E05 quality release."""
        for quality in ("480p", "576p", "720p", "1080p", "2160p"):
            with self.subTest(quality=quality):
                relative = f"Show.S01E05-{quality}/01.mkv"
                self.assertEqual(self.media._episode(relative, "Pack"), (1, 5))
        self.assertEqual(self.media._episode("Show.S01E01-03/02.mkv", "Pack"), (1, 2))
        self.assertIsNone(self.media._episode("Show.S01E01-E03.mkv", "Pack"))

    def test_recognized_container_suffixes_reconcile_movie_history(self) -> None:
        """Equivalent fallback releases share progress across their containers."""
        first_key = None
        for index, name in enumerate(
            (
                "Example.Movie.2020.mkv",
                "Example.Movie.2020.mp4",
                "Example.Movie.2020.1080p.mkv",
                "Example.Movie.2020.MKV",
            )
        ):
            with self.subTest(name=name):
                torrent = self.torrent(str(index + 4) * 40, name, [name], "movies")
                self.catalog.ingest([torrent], now=100 + index)
                row = self.rows(torrent)[0]
                if first_key is None:
                    first_key = row["content_key"]
                    self.catalog.progress(first_key, position=731, total=2400, now=101)
                self.assertEqual(row["content_key"], first_key)
                self.assertEqual(
                    self.catalog.state["items"][first_key]["progress"]["position"], 731
                )
                self.assertEqual(row["title"], "Example Movie 2020")
                self.assertEqual(row["year"], 2020)

    def test_explicit_movie_title_and_noncontainer_suffix_remain_authoritative(
        self,
    ) -> None:
        """Strip only recognized filename containers, preserving explicit NFO text."""
        name = "Example.Movie.2020.mkv"
        torrent = self.torrent("e" * 40, name, [name], "movies")
        (self.download / name).with_suffix(".nfo").write_text(
            "<movie><title>Authoritative.mkv</title><year>2020</year></movie>"
        )
        self.catalog.ingest([torrent], now=100)
        self.assertEqual(self.rows(torrent)[0]["title"], "Authoritative.mkv")
        self.assertEqual(
            self.media._title("Example.Movie.2020.extended"),
            "Example Movie 2020 extended",
        )


if __name__ == "__main__":
    unittest.main()
