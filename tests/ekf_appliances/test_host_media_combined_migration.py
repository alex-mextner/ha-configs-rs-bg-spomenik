"""Migrate formerly merged multi-episode assets without borrowing episode history."""

# Keep standalone discovery and real unittest assertions for these offline cases.
# ruff: noqa: INP001, PT009, PT027
from __future__ import annotations

import copy
import runpy
import types
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

fixture = types.SimpleNamespace(
    **runpy.run_path(
        str(Path(__file__).with_name("test_host_media_identity_parsing_v11.py"))
    )
)


class CombinedMigrationTests(fixture.IdentityParsingTests):
    """Exercise both enumeration orders from a durable pre-change catalogue."""

    def _predecessor_path_metadata(
        self, metadata: dict[str, Any], path: str | Path, **_options: Any
    ) -> tuple[dict[str, Any], str]:
        """Recreate the prior generic resolver only while seeding saved history."""
        return self.catalog.resolve_identity(metadata), str(path)

    def _assert_shared_identity_migration(self, *, reverse: bool) -> None:
        single_name, combined_name = "Show.S01E01.mkv", "Show.S01E01-E02.mkv"
        single = self.torrent("a" * 40, "Show", [single_name])
        combined = self.torrent("b" * 40, "Show", [combined_name])
        nfo = (
            "<episodedetails><title>Pilot</title><season>1</season><episode>1</episode>"
            '<uniqueid type="tvdb">10</uniqueid></episodedetails>'
        )
        for name in (single_name, combined_name):
            (self.download / name).with_suffix(".nfo").write_text(nfo)

        def legacy_metadata(path, _relative, torrent, _source) -> dict[str, Any]:
            # Seed the prior numbered-NFO interpretation through the real helper.
            return {
                "ambiguous": False,
                **self.catalog._episode_metadata(
                    path,
                    torrent,
                    "Show",
                    self.media._read_nfo(path.with_suffix(".nfo")),
                    number=(1, 1),
                ),
            }

        with (
            patch.object(self.catalog, "_metadata", side_effect=legacy_metadata),
            patch.object(
                self.catalog,
                "resolve_path_metadata",
                side_effect=self._predecessor_path_metadata,
                create=True,
            ),
        ):
            self.assertEqual(
                self.catalog.ingest([single, combined], now=100)["errors"], []
            )
        key = self.rows(single)[0]["content_key"]
        self.assertEqual(key, "episode:tvdb:10")
        self.assertEqual(self.rows(combined)[0]["content_key"], key)
        self.catalog.progress(key, position=731, total=2400, now=101)
        progress = copy.deepcopy(self.catalog.state["items"][key]["progress"])
        self.catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )
        self.assertEqual(self.rows(combined)[0]["content_key"], key)
        self.catalog.register_source(
            {
                "hash": "b" * 40,
                "managed_queue": True,
                "creation_instance": {
                    "id": 7,
                    "daemon_epoch": "00000000-0000-4000-8000-000000000001:123:456",
                },
            }
        )
        ordered = [combined, single] if reverse else [single, combined]
        self.assertEqual(self.catalog.ingest(ordered, now=102)["errors"], [])
        separate = self.rows(combined)[0]
        separate_key = separate["content_key"]
        self.assertNotEqual(separate_key, key)
        self.assertTrue(separate_key.startswith("file:"))
        self.assertTrue(separate["ambiguous"])
        self.assertEqual(separate["progress"], {})
        self.assertEqual(self.media._identity.content_ids(separate), {})
        self.assertEqual(self.catalog.state["items"][key]["progress"], progress)
        self.assertFalse(self.catalog.state["items"][key]["ambiguous"])
        retired = self.catalog.state["items"][key]["assets"][
            "retired:" + "b" * 40 + ":0"
        ]
        self.assertFalse(retired["available"])
        self.assertEqual(retired["superseded_by"], separate_key)
        self.assertEqual(self.catalog.find_path(self.download / single_name), key)
        self.assertEqual(
            self.catalog.find_path(self.download / combined_name), separate_key
        )
        self.assertEqual(
            self.catalog.queue_plan(combined, free_bytes=10**12)["status"],
            "ambiguous_episodes",
        )
        with self.assertRaisesRegex(self.media.MediaError, "no_completed_media"):
            self.catalog.select("series", torrent_hash="b" * 40)
        self.assertEqual(
            self.catalog.select("series", torrent_hash="a" * 40)["content_key"], key
        )
        self.catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )
        self.assertEqual(self.catalog.ingest(ordered, now=103)["errors"], [])
        self.assertEqual(self.rows(combined)[0]["content_key"], separate_key)
        self.assertTrue(self.rows(combined)[0]["ambiguous"])
        self.assertEqual(self.rows(combined)[0]["progress"], {})
        self.assertEqual(self.rows(single)[0]["content_key"], key)
        self.assertEqual(self.rows(single)[0]["progress"], progress)

    def test_merged_catalogue_splits_combined_file_after_single(self) -> None:
        self._assert_shared_identity_migration(reverse=False)

    def test_merged_catalogue_splits_combined_file_before_single(self) -> None:
        self._assert_shared_identity_migration(reverse=True)


if __name__ == "__main__":
    unittest.main()
