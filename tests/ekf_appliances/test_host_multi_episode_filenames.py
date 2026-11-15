"""Combined episode files cannot inherit one constituent episode's history."""

# Preserve the existing nonpackage unittest discovery and real assertions.
# ruff: noqa: PT009, INP001
import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace

fixture = SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_host_media_nfo.py")))
)


class MultiEpisodeFilenameTests(unittest.TestCase):
    """Exercise filename parsing, real catalogue identity and queue admission."""

    @classmethod
    def setUpClass(cls) -> None:
        """Load the real catalogue and its adjacent parser modules."""
        fixture.MediaNfoTests.setUpClass.__func__(cls)

    setUp = fixture.MediaNfoTests.setUp
    torrent = fixture.MediaNfoTests.torrent
    ingest = fixture.MediaNfoTests.ingest

    def test_multiple_episode_filenames_override_single_episode_context(self) -> None:
        """Explicit ranges stay ambiguous even inside a numbered episode folder."""
        for name in (
            "Show.S01E01-E02.mkv",
            "Show.S01E01-S01E02.mkv",
            "Show.S01E01E02.mkv",
            "Show.S01E01.E02.mkv",
            "Show.1x01-02.mkv",
            "Show.S01E01.S01E02.mkv",
        ):
            with self.subTest(name=name):
                self.assertIsNone(
                    self.media._episode("Show.S01E01/" + name, "Show.S01")
                )

    def test_combined_file_keeps_distinct_history_and_blocks_queue(self) -> None:
        """A watched E01 cannot mark a combined E01-E02 file as watched."""
        names = ["Show.S01E01.mkv", "Show.S01E02.mkv"]
        first = self.torrent(names, complete=2, title="Show.S01.1080p")
        self.ingest(first)
        initial = self.catalog.state["torrents"]["a" * 40]["file_keys"]
        first_key = initial["0"]
        self.catalog.state["items"][first_key]["progress"] = {
            "playcount": 1,
            "position": 731,
            "total": 2400,
        }
        expanded = self.torrent(
            [*names, "Show.S01E01-E02.mkv"], complete=3, title="Show.S01.1080p"
        )
        self.ingest(expanded)
        record = self.catalog.state["torrents"]["a" * 40]
        keys = record["file_keys"]
        self.assertEqual(len(set(keys.values())), 3)
        combined = self.catalog.state["items"][keys["2"]]
        self.assertTrue(combined.get("ambiguous"))
        self.assertEqual(combined.get("progress", {}).get("playcount", 0), 0)
        self.assertEqual(combined.get("progress", {}).get("position", 0), 0)
        self.assertEqual(
            self.catalog._queue_episodes(expanded, record, "a" * 40),
            {"status": "ambiguous_episodes"},
        )
        self.assertEqual(
            self.catalog.state["items"][first_key]["progress"]["position"], 731
        )

    def test_single_episode_resolution_and_repeated_same_marker_stay_valid(
        self,
    ) -> None:
        """Quality suffixes and repeated identical numbering are not a second episode."""
        for name in (
            "Show.S01E01-720p.mkv",
            "Show.S01E01.1080p.mkv",
            "Show.S01E01.S1E1.mkv",
            "Show.1x01.mkv",
        ):
            with self.subTest(name=name):
                self.assertEqual(self.media._episode(name, "Show"), (1, 1))


if __name__ == "__main__":
    unittest.main()
