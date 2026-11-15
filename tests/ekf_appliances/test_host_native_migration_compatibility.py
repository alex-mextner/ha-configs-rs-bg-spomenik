"""Retain exact-path history through conservative metadata migrations."""

# Keep standalone discovery and real unittest assertions.
# ruff: noqa: INP001, PT009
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
        str(Path(__file__).with_name("test_host_movie_title_migration.py"))
    )
)
native_fixture = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_host_kodi_media_identity.py")))
)


class NativeMigrationCompatibilityTests(fixture.MovieTitleMigrationTests):
    """Import saved native rows through the real catalogue and controller."""

    def _controller(self, rows: dict[str, Any]) -> tuple[Any, list[Any]]:
        return native_fixture.MediaIdentityTests.controller(self, rows)

    @staticmethod
    def _movie_row(path: Path, title: str) -> dict[str, Any]:
        return {
            "movieid": 1,
            "file": str(path),
            "title": title,
            "year": 2020,
            "uniqueid": {},
            "playcount": 2,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 731, "total": 2400},
        }

    def _assert_enriched_native_file_history(self, enrichment: str) -> None:
        name = "Show.S01E01-E02.mkv"
        path = self.download / name
        controller, writes = self._controller({})
        self.addCleanup(controller.close)
        controller.import_file_history([self._movie_row(path, path.stem)])
        key = self.catalog.find_path(path)
        self.assertEqual(
            self.catalog.state["items"][key]["identity_basis"], "native_file"
        )
        self._reload()
        torrent = self.torrent("a" * 40, "Show", [name])
        if enrichment == "show_nfo":
            (self.download / "tvshow.nfo").write_text(
                '<tvshow><title>Show</title><uniqueid type="tvdb">42</uniqueid>'
                "</tvshow>"
            )
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        self.assertEqual(self.rows(torrent)[0]["content_key"], key)
        if enrichment == "native_episode":
            native = {
                "episodeid": 1,
                "file": str(path),
                "title": path.stem,
                "showtitle": "Show",
                "season": -1,
                "episode": -1,
                "uniqueid": {},
                "playcount": 2,
                "lastplayed": "2026-01-01 12:00:00",
                "resume": {"position": 731, "total": 2400},
            }
            controller, native_writes = self._controller({"episodes": [native]})
            self.addCleanup(controller.close)
            self.assertEqual(controller.import_library(restore=False)["episodes"], 1)
            self.assertEqual(native_writes, [])
        item = self.catalog.state["items"][key]
        self.assertEqual(
            item["identity_basis"],
            "show_provider" if enrichment == "show_nfo" else "normalized_title",
        )
        progress = copy.deepcopy(item["progress"])
        self.assertEqual((progress["position"], progress["playcount"]), (731, 2))
        self._reload()
        for now in (103, 104):
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            item = self.rows(torrent)[0]
            self.assertEqual(item["content_key"], key)
            self.assertEqual(item["progress"], progress)
            self.assertTrue(item["ambiguous"])
            self.assertEqual(self.catalog.native_path_owner(path), (key, False))
            selected = self.catalog.select_manual_file(path)
            self.assertEqual(selected["content_key"], key)
            self.assertEqual(selected["resume"]["position"], 731)
            self.assertEqual(selected["resume"]["playcount"], 2)
            self.assertEqual(len(self.catalog.state["items"]), 1)
            self._reload()
        self.assertEqual(writes, [])

    @staticmethod
    def _provider_episode_row(
        path: Path, *, numbered: bool, position: int, count: int
    ) -> dict[str, Any]:
        return {
            "episodeid": 1 if numbered else 2,
            "file": str(path),
            "title": "Pilot" if numbered else path.stem,
            "showtitle": "Show",
            "season": 1 if numbered else -1,
            "episode": 1 if numbered else -1,
            "uniqueid": {"tvdb": "10"},
            "playcount": count,
            "lastplayed": (
                "2026-01-02 12:00:00" if numbered else "2026-01-01 12:00:00"
            ),
            "resume": {"position": position, "total": 2400},
        }

    def test_isolated_combined_episode_provider_keeps_exact_native_history(
        self,
    ) -> None:
        name = "Show.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Show", [name])
        path = self.download / name
        controller, writes = self._controller({})
        self.addCleanup(controller.close)
        controller.import_file_history([self._movie_row(path, path.stem)])
        key = self.catalog.find_path(path)
        self._reload()
        row = self._provider_episode_row(path, numbered=False, position=731, count=2)
        controller, native_writes = self._controller({"episodes": [row]})
        self.addCleanup(controller.close)
        self.assertEqual(controller.import_library(restore=False)["episodes"], 1)
        self.assertEqual(self.catalog.find_path(path), key)
        self.assertEqual(
            self.media._identity.content_ids(self.catalog.state["items"][key]),
            {},
        )
        self._reload()
        for now in (103, 104):
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            item = self.rows(torrent)[0]
            self.assertEqual(item["content_key"], key)
            self.assertTrue(item["ambiguous"])
            self.assertEqual(
                (item["progress"]["position"], item["progress"]["playcount"]),
                (731, 2),
            )
            selected = self.catalog.select_manual_file(path)
            self.assertEqual(
                (selected["resume"]["position"], selected["resume"]["playcount"]),
                (731, 2),
            )
            self._reload()
        self.assertEqual(writes + native_writes, [])
        self._assert_combined_native_alias(torrent, key, path)

    def _assert_combined_native_alias(
        self, torrent: dict[str, Any], key: str, path: Path
    ) -> None:
        item = self.rows(torrent)[0]
        asset = item["assets"]["a" * 40 + ":0"]
        alias = Path(asset["library_path"])
        self.assertNotEqual(alias, path)
        alias.parent.mkdir(parents=True, exist_ok=True)
        alias.symlink_to(path)
        single = self.torrent("b" * 40, "Show", ["Show.S01E01.mkv"])
        self.assertEqual(self.catalog.ingest([torrent, single], now=105)["errors"], [])
        rows = [
            self._provider_episode_row(
                self.download / "Show.S01E01.mkv", numbered=True, position=900, count=3
            ),
            self._provider_episode_row(alias, numbered=True, position=731, count=2),
        ]
        rows[1]["episodeid"] = 2
        controller, writes = self._controller({"episodes": rows})
        self.addCleanup(controller.close)
        self.assertEqual(controller.import_library(restore=True)["episodes"], 2)
        self.assertEqual(self.catalog.find_path(path), key)
        self._assert_provider_pair(torrent, single, imported=True)
        self.assertEqual(writes, [])
        self._reload()
        self.assertEqual(self.catalog.ingest([torrent, single], now=106)["errors"], [])
        self._assert_provider_pair(torrent, single, imported=True)
        path.unlink()
        self.assertTrue(alias.is_symlink())
        self.assertFalse(alias.exists())
        controller, missing_writes = self._controller({"episodes": rows})
        self.addCleanup(controller.close)
        for _attempt in range(2):
            self.assertEqual(controller.import_library(restore=True)["episodes"], 2)
            self.assertEqual(self.catalog.find_path(alias), key)
            item = self.catalog.state["items"][key]
            self.assertTrue(item["ambiguous"])
            self.assertEqual(
                (item["progress"]["position"], item["progress"]["playcount"]),
                (731, 2),
            )
            self.assertNotEqual(
                self.catalog.find_path(self.download / "Show.S01E01.mkv"), key
            )
        self.assertEqual(missing_writes, [])
        self._reload()
        self.assertEqual(self.catalog.state["items"][key]["progress"]["position"], 731)
        alias.unlink()
        alias.symlink_to(self.download / "Show.S01E01.mkv")
        self.assertFalse(self.media._identity.native_source_matches_path(asset, alias))

    def _assert_provider_pair(
        self, combined: dict[str, Any], single: dict[str, Any], *, imported: bool
    ) -> None:
        combined_item, single_item = self.rows(combined)[0], self.rows(single)[0]
        combined_path = self.download / "Show.S01E01-E02.mkv"
        single_path = self.download / "Show.S01E01.mkv"
        self.assertNotEqual(
            combined_item["content_key"],
            single_item["content_key"],
            str(
                {
                    "combined": combined_item["progress"],
                    "single": single_item["progress"],
                    "after_native_reimport": imported,
                }
            ),
        )
        self.assertTrue(combined_item["ambiguous"])
        self.assertFalse(single_item["ambiguous"])
        self.assertEqual(self.media._identity.content_ids(combined_item), {})
        if not imported:
            self.assertEqual(combined_item["progress"], {})
        else:
            self.assertEqual(
                (
                    combined_item["progress"]["position"],
                    combined_item["progress"]["playcount"],
                ),
                (731, 2),
            )
        self.assertEqual(
            (single_item["progress"]["position"], single_item["progress"]["playcount"]),
            (900, 3),
        )
        self.assertEqual(
            self.catalog.native_path_owner(combined_path),
            (combined_item["content_key"], False),
        )
        self.assertEqual(
            self.catalog.native_path_owner(single_path),
            (single_item["content_key"], False),
        )
        selected = self.catalog.select_manual_file(combined_path)
        if imported:
            self.assertEqual(
                (selected["resume"]["position"], selected["resume"]["playcount"]),
                (731, 2),
            )
        else:
            self.assertEqual(selected["resume"], {})
        try:
            self.catalog.select("series", torrent_hash="a" * 40)
        except self.media.MediaError as error:
            self.assertEqual(str(error), "no_completed_media")
        else:
            self.fail("Combined release became automatically selectable")

    @staticmethod
    def _predecessor_native_resolution(
        metadata: dict[str, Any], *args: Any, **options: Any
    ) -> tuple[dict[str, Any], str]:
        """Seed the saved V14 catalogue through its exact old generic resolver."""
        return options["resolve"](metadata), args[1]

    def _assert_provider_merge_isolated(self, *, combined_first: bool) -> None:
        combined_name = "Show.S01E01-E02.mkv"
        single_name = "Show.S01E01.mkv"
        combined = self.torrent("a" * 40, "Show", [combined_name])
        single = self.torrent("b" * 40, "Show", [single_name])
        combined_path, single_path = (
            self.download / combined_name,
            self.download / single_name,
        )
        controller, writes = self._controller({})
        self.addCleanup(controller.close)
        controller.import_file_history(
            [self._movie_row(combined_path, combined_path.stem)]
        )
        original_key = self.catalog.find_path(combined_path)
        self._reload()
        rows = [
            self._provider_episode_row(
                single_path, numbered=True, position=900, count=3
            ),
            self._provider_episode_row(
                combined_path, numbered=False, position=731, count=2
            ),
        ]
        controller, native_writes = self._controller({"episodes": rows})
        self.addCleanup(controller.close)
        with patch.object(
            self.media._identity,
            "resolve_native_path_metadata",
            self._predecessor_native_resolution,
            create=True,
        ):
            self.assertEqual(controller.import_library(restore=False)["episodes"], 2)
        self.assertEqual(self.catalog.find_path(combined_path), original_key)
        self.assertEqual(self.catalog.find_path(single_path), original_key)
        self.assertEqual(
            self.media._identity.content_ids(self.catalog.state["items"][original_key]),
            {"tvdb": "10"},
        )
        self._reload()
        order = [combined, single] if combined_first else [single, combined]
        for now in (103, 104):
            self.assertEqual(self.catalog.ingest(order, now=now)["errors"], [])
            self._assert_provider_pair(combined, single, imported=False)
            self._reload()
        controller, restore_writes = self._controller({"episodes": rows})
        self.addCleanup(controller.close)
        self.assertEqual(controller.import_library(restore=True)["episodes"], 2)
        self._assert_provider_pair(combined, single, imported=True)
        self.assertEqual(writes + native_writes + restore_writes, [])
        self._reload()
        self.assertEqual(self.catalog.ingest(order, now=105)["errors"], [])
        self._assert_provider_pair(combined, single, imported=True)
        self._reload()
        self._assert_provider_pair(combined, single, imported=True)

    def test_provider_merge_separates_combined_before_single(self) -> None:
        self._assert_provider_merge_isolated(combined_first=True)

    def test_provider_merge_separates_combined_after_single(self) -> None:
        self._assert_provider_merge_isolated(combined_first=False)

    def test_native_file_history_survives_show_provider_enrichment(self) -> None:
        self._assert_enriched_native_file_history("show_nfo")

    def test_native_file_history_survives_native_episode_enrichment(self) -> None:
        self._assert_enriched_native_file_history("native_episode")

    def test_native_file_combined_history_survives_ingest_and_reload(self) -> None:
        name = "Show.S01E01-E02.mkv"
        path = self.download / name
        controller, writes = self._controller({})
        controller.import_file_history([self._movie_row(path, path.stem)])
        key = self.catalog.find_path(path)
        self.assertEqual(
            self.catalog.state["items"][key]["identity_basis"], "native_file"
        )
        self.assertEqual(self.catalog.state["items"][key]["progress"]["position"], 731)
        self._reload()
        torrent = self.torrent("a" * 40, "Show", [name])
        for now in (102, 103):
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            item = self.rows(torrent)[0]
            self.assertEqual(item["content_key"], key)
            self.assertTrue(item["ambiguous"])
            self.assertEqual(self.media._identity.content_ids(item), {})
            selected = self.catalog.select_manual_file(path)
            self.assertEqual(selected["content_key"], key)
            self.assertEqual(selected["resume"]["position"], 731)
            self.assertEqual(selected["resume"]["playcount"], 2)
            self.assertEqual(len(self.catalog.state["items"]), 1)
            self._reload()
        self.assertEqual(writes, [])

    def test_cached_legacy_title_keeps_migrated_movie_available_after_reload(
        self,
    ) -> None:
        name = "Example.Movie.2020.mkv"
        torrent, key, _progress = self._saved_movie(name, "b" * 40)
        old_title = "Example Movie 2020 mkv"
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        item = self.rows(torrent)[0]
        alias = Path(item["assets"]["b" * 40 + ":0"]["library_path"])
        self._reload()
        for path in (self.download / name, alias):
            with self.subTest(native_path=str(path)):
                controller, writes = self._controller(
                    {"movies": [self._movie_row(path, old_title)]}
                )
                controller.import_library(restore=False)
                self.assertEqual(self.catalog.find_path(path), key)
                selected = self.catalog.select("movies", torrent_hash="b" * 40)
                self.assertEqual(selected["content_key"], key)
                self.assertEqual(selected["title"], "Example Movie 2020")
                self.assertEqual(selected["resume"]["position"], 731)
                self.assertEqual(selected["resume"]["playcount"], 2)
                self.assertNotIn(
                    "superseded_by",
                    self.catalog.state["items"][key]["assets"]["b" * 40 + ":0"],
                )
                self.assertEqual(writes, [])
                self._reload()
                self.assertEqual(self.catalog.ingest([torrent], now=103)["errors"], [])
                self.assertEqual(self.rows(torrent)[0]["content_key"], key)
                self.assertEqual(len(self.catalog.state["items"]), 1)

    def test_cached_title_compatibility_keeps_native_evidence_boundaries(self) -> None:
        for index, change in enumerate(
            ("title", "year", "provider", "stored_provider", "foreign_path")
        ):
            with self.subTest(change=change):
                name = f"Boundary{index}.Movie.2020.mkv"
                digest = str(index + 3) * 40
                torrent, key, progress = self._saved_movie(name, digest)
                self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
                if change == "stored_provider":
                    (self.download / name).with_suffix(".nfo").write_text(
                        f"<movie><title>Boundary{index} Movie 2020</title>"
                        '<year>2020</year><uniqueid type="tmdb">7</uniqueid></movie>'
                    )
                    self.assertEqual(
                        self.catalog.ingest([torrent], now=103)["errors"], []
                    )
                self._reload()
                path = self.download / name
                row = self._movie_row(path, f"Boundary{index} Movie 2020 mkv")
                row["resume"] = {"position": 19, "total": 2400}
                if change == "title":
                    row["title"] = "Different Movie 2020 mkv"
                elif change == "year":
                    row["year"] = 2021
                elif change == "provider":
                    row["uniqueid"] = {"tmdb": "9"}
                elif change == "foreign_path":
                    path = self.download / "unrelated" / name
                    path.parent.mkdir(exist_ok=True)
                    path.write_bytes(b"different video")
                    row["file"] = str(path)
                controller, writes = self._controller({"movies": [row]})
                controller.import_library(restore=False)
                current = self.catalog.find_path(path)
                self.assertNotEqual(current, key)
                self.assertEqual(self.catalog.state["items"][key]["progress"], progress)
                self.assertEqual(
                    self.catalog.state["items"][current]["progress"]["position"], 19
                )
                self.assertEqual(writes, [])
                self._reload()
                self.assertNotEqual(self.catalog.find_path(path), key)
                self.assertEqual(
                    self.catalog.state["items"][key]["progress"]["position"], 731
                )

    def test_similar_suffix_without_recorded_upgrade_does_not_borrow_history(
        self,
    ) -> None:
        name = "Unmigrated.Movie.2020.mkv"
        torrent = self.torrent("f" * 40, name, [name], "movies")
        self.assertEqual(self.catalog.ingest([torrent], now=100)["errors"], [])
        key = self.rows(torrent)[0]["content_key"]
        self.catalog.progress(key, position=731, total=2400, playcount=2, now=101)
        progress = copy.deepcopy(self.catalog.state["items"][key]["progress"])
        self._reload()
        row = self._movie_row(self.download / name, "Unmigrated Movie 2020 mkv")
        row["resume"] = {"position": 19, "total": 2400}
        controller, writes = self._controller({"movies": [row]})
        controller.import_library(restore=False)
        self.assertNotEqual(self.catalog.find_path(self.download / name), key)
        self.assertEqual(self.catalog.state["items"][key]["progress"], progress)
        self.assertEqual(writes, [])


if __name__ == "__main__":
    unittest.main()
