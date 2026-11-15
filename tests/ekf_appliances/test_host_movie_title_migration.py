"""Preserve saved movie history across the recognized-container title upgrade."""

# Keep standalone discovery and real unittest assertions for offline migrations.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import copy
import re
import runpy
import types
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

fixture = types.SimpleNamespace(
    **runpy.run_path(
        str(Path(__file__).with_name("test_host_media_combined_migration.py"))
    )
)


def legacy_title(value: Any, cut: re.Pattern[str]) -> str:
    """Reproduce the exact V10 fallback title used to create the saved catalogue."""
    text = re.sub(r"[._]+", " ", str(value))
    match = cut.search(text)
    if match and match.start() > 1:
        text = text[: match.start()]
    text = re.sub(r"[\[\]]", " ", text)
    return re.sub(r"\s+", " ", text).strip(" -()")[:160] or "Без названия"


class MovieTitleMigrationTests(fixture.CombinedMigrationTests):
    """Upgrade a durable legacy fallback while retaining evidence boundaries."""

    def _reload(self) -> None:
        self.catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )

    def _saved_movie(self, name: str, digest: str, *, provider: str = "") -> tuple:
        torrent = self.torrent(digest, name, [name], "movies")
        old_title = legacy_title(name, self.media.CUT)
        if provider:
            (self.download / name).with_suffix(".nfo").write_text(
                f"<movie><title>{old_title}</title><year>2020</year>"
                f'<uniqueid type="tmdb">{provider}</uniqueid></movie>'
            )
        with patch.object(
            self.media,
            "_title",
            side_effect=lambda value: legacy_title(value, self.media.CUT),
        ):
            self.assertEqual(self.catalog.ingest([torrent], now=100)["errors"], [])
        item = self.rows(torrent)[0]
        key = item["content_key"]
        self.assertEqual(item["title"], old_title)
        self.catalog.progress(key, position=731, total=2400, playcount=2, now=101)
        progress = copy.deepcopy(item["progress"])
        self._reload()
        self.assertEqual(self.rows(torrent)[0]["progress"], progress)
        self.assertEqual(self.rows(torrent)[0]["title"], old_title)
        return torrent, key, progress

    def test_saved_container_title_upgrade_preserves_selected_history(self) -> None:
        name = "Example.Movie.2020.mkv"
        torrent, key, progress = self._saved_movie(name, "a" * 40)
        self.assertEqual(self.rows(torrent)[0]["identity_basis"], "normalized_title")
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        row = self.rows(torrent)[0]
        self.assertEqual(row["content_key"], key)
        self.assertEqual(row["title"], "Example Movie 2020")
        self.assertEqual(row["progress"], progress)
        self.assertEqual(self.catalog.find_path(self.download / name), key)
        self.assertEqual(self.catalog.select("movies")["content_key"], key)
        second_name = "Example.Movie.2020.mp4"
        second = self.torrent("b" * 40, second_name, [second_name], "movies")
        self.assertEqual(self.catalog.ingest([torrent, second], now=103)["errors"], [])
        self.assertEqual(self.rows(second)[0]["content_key"], key)
        self.assertEqual(self.rows(second)[0]["progress"], progress)
        self._reload()
        self.assertEqual(self.catalog.ingest([second, torrent], now=104)["errors"], [])
        self.assertEqual(self.rows(torrent)[0]["content_key"], key)
        self.assertEqual(self.rows(torrent)[0]["progress"], progress)
        self.assertEqual(self.rows(second)[0]["progress"], progress)
        self.assertEqual(len(self.catalog.state["items"]), 1)

    def test_upgrade_refuses_changed_source_title_year_or_provider(self) -> None:
        for index, change in enumerate(
            ("source", "title", "year", "new_provider", "provider_conflict")
        ):
            with self.subTest(change=change):
                name = f"Case{index}.Movie.2020.mkv"
                torrent, key, progress = self._saved_movie(
                    name,
                    str(index + 3) * 40,
                    provider="1" if change == "provider_conflict" else "",
                )
                if change == "source":
                    torrent["name"] = "Different.Movie.2020.mkv"
                else:
                    title = (
                        "Different Movie"
                        if change == "title"
                        else f"Case{index} Movie 2020"
                    )
                    year = 2021 if change == "year" else 2020
                    provider = (
                        '<uniqueid type="tmdb">2</uniqueid>'
                        if "provider" in change
                        else ""
                    )
                    (self.download / name).with_suffix(".nfo").write_text(
                        f"<movie><title>{title}</title><year>{year}</year>{provider}</movie>"
                    )
                self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
                current = self.rows(torrent)[0]
                self.assertNotEqual(current["content_key"], key)
                self.assertEqual(current["progress"], {})
                self.assertEqual(self.catalog.state["items"][key]["progress"], progress)
                self.assertEqual(
                    self.catalog.find_path(self.download / name), current["content_key"]
                )
                self._reload()
                self.assertEqual(self.rows(torrent)[0]["progress"], {})
                self.assertEqual(self.catalog.state["items"][key]["progress"], progress)


if __name__ == "__main__":
    unittest.main()
