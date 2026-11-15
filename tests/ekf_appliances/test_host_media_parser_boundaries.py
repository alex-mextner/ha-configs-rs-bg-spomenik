"""Season context and generated NFO scalars retain independent valid media."""

# Preserve the existing nonpackage unittest runner and its real assertions.
# ruff: noqa: PT009, INP001
import runpy
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

nfo_fixture = SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_host_media_nfo.py")))
)


class ParserBoundaryTests(unittest.TestCase):
    """Exercise the real parser through catalogue ingestion and NFO output."""

    @classmethod
    def setUpClass(cls) -> None:
        """Load the same complete production catalogue as the NFO fixture."""
        nfo_fixture.MediaNfoTests.setUpClass.__func__(cls)

    setUp = nfo_fixture.MediaNfoTests.setUp
    torrent = nfo_fixture.MediaNfoTests.torrent
    ingest = nfo_fixture.MediaNfoTests.ingest

    def test_nearest_season_folder_keeps_three_pack_episodes_distinct(self) -> None:
        """A multi-season parent must not overrule the actual containing season."""
        torrent = self.torrent(
            [f"Show.S01-S03/Season {season}/01.mkv" for season in (1, 2, 3)],
            complete=3,
            title="Show.S01-S03.1080p",
        )
        self.ingest(torrent)
        keys = self.catalog.state["torrents"]["a" * 40]["file_keys"]
        self.assertEqual(len(set(keys.values())), 3)
        items = [self.catalog.state["items"][keys[str(index)]] for index in range(3)]
        self.assertEqual(
            [(row["season"], row["episode"]) for row in items], [(1, 1), (2, 1), (3, 1)]
        )
        items[0]["progress"] = {"playcount": 1, "position": 731, "total": 2400}
        self.ingest(torrent)
        self.assertEqual(items[1].get("progress", {}).get("playcount", 0), 0)
        self.assertEqual(items[2].get("progress", {}).get("position", 0), 0)

    def test_context_only_range_is_ambiguous_but_named_episode_wins(self) -> None:
        """Numbered filenames need an unambiguous season; S/E filenames stand alone."""
        self.assertIsNone(
            self.media._episode("Show.S01-S03/01.mkv", "Show.S01-S03.1080p")
        )
        self.assertEqual(
            self.media._episode("Show.S01-S03/Season 2/Show.S03E04.mkv", "Show"),
            (3, 4),
        )
        self.assertEqual(
            self.media._episode("Show.S01-S03/Season 2/01.mkv", "Show"), (2, 1)
        )

    def test_forbidden_provenance_is_valid_and_second_refresh_is_unchanged(
        self,
    ) -> None:
        """Invalid release text cannot produce an unreadable NFO or endless rescans."""
        torrent = self.torrent(["Feature.mkv"], complete=1, title="Feature\x01 & Ω 😀")
        self.ingest(torrent)
        selected = self.catalog.select("movies")
        generated = Path(selected["library_path"]).with_suffix(".nfo")
        first = generated.read_bytes()
        node = self.media.parse_nfo(first)
        self.assertNotIn("\x01", node.findtext("plot"))
        self.assertIn("Feature & Ω 😀", node.findtext("plot"))
        self.catalog.state["pending_scan"] = []
        self.assertEqual(self.ingest(torrent)["pending_scan"], [])
        self.assertEqual(generated.read_bytes(), first)

    def test_shared_scalar_writers_preserve_valid_unicode_and_whitespace(self) -> None:
        """Only XML-forbidden scalars are removed, including provider text."""
        value = "A\x00\x01\x0b\x0c\x1f\ud800\ufffe\uffffB\t\n\rΩ😀 & < >"
        root = ET.Element("movie")
        self.media._parsing.put(root, "title", value)
        self.media._parsing.sync_uniqueids(
            root, {"tmdb": "10\x01"}, ("tmdb",), fallback="fallback"
        )
        parsed = self.media.parse_nfo(ET.tostring(root, encoding="utf-8"))
        self.assertEqual(parsed.findtext("title"), "AB\t\n\nΩ😀 & < >")
        self.assertEqual(parsed.findtext("uniqueid"), "10")

    def test_explicit_episode_folder_precedes_numbered_file_in_outer_season(
        self,
    ) -> None:
        """A file named 01 inside an explicit E05 folder is episode five."""
        torrent = self.torrent(
            [f"Show.S01/Show.S01E{episode:02d}/01.mkv" for episode in (5, 6)],
            complete=2,
            title="Show.S01.1080p",
        )
        self.ingest(torrent)
        keys = self.catalog.state["torrents"]["a" * 40]["file_keys"]
        self.assertEqual(len(set(keys.values())), 2)
        items = [self.catalog.state["items"][keys[str(index)]] for index in range(2)]
        self.assertEqual(
            [(row["season"], row["episode"]) for row in items], [(1, 5), (1, 6)]
        )
        self.assertEqual(
            self.media._episode(
                "Show.S01E01-S03E20/Season 2/01.mkv", "Show.S01E01-S03E20"
            ),
            (2, 1),
        )
