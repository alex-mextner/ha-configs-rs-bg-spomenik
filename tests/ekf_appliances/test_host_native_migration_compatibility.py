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
        with (
            patch.object(
                self.media._identity,
                "resolve_native_path_metadata",
                self._predecessor_native_resolution,
                create=True,
            ),
            patch.object(
                self.catalog,
                "resolve_path_metadata",
                side_effect=self._predecessor_path_metadata,
                create=True,
            ),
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

    @staticmethod
    def _migration_instance(torrent: dict[str, Any], native_id: int) -> None:
        torrent.update(
            id=native_id,
            _daemon_epoch="00000000-0000-4000-8000-000000000001:123:456",
            addedDate=10,
        )

    def _import_migration_rows(
        self, rows: dict[str, Any], *, restore: bool = True
    ) -> list[Any]:
        controller, writes = self._controller(rows)
        try:
            result = controller.import_library(restore=restore)
            self.assertEqual(result["episodes"], len(rows.get("episodes", [])))
            self.assertEqual(result["movies"], len(rows.get("movies", [])))
        finally:
            controller.close()
        return writes

    def _save_exact_file_history(self, path: Path) -> str:
        controller, writes = self._controller({})
        try:
            controller.import_file_history([self._movie_row(path, path.stem)])
        finally:
            controller.close()
        self.assertEqual(writes, [])
        key = self.catalog.find_path(path)
        self.assertIsNotNone(key)
        self._assert_migration_progress(key, 731, 2)
        return key

    def _assert_migration_progress(self, key: str, position: int, count: int) -> None:
        progress = self.catalog.state["items"][key]["progress"]
        self.assertEqual(
            (progress.get("position", 0), progress.get("playcount", 0)),
            (position, count),
        )

    @staticmethod
    def _migration_episode(
        path: Path, title: str, *, native_id: int = 2, position: int = 0, count: int = 0
    ) -> dict[str, Any]:
        return {
            "episodeid": native_id,
            "file": str(path),
            "title": path.stem,
            "showtitle": title,
            "season": -1,
            "episode": -1,
            "uniqueid": {},
            "playcount": count,
            "lastplayed": "2026-01-01 12:00:00" if position or count else "",
            "resume": {"position": position, "total": 2400},
        }

    @staticmethod
    def _migration_show_rows(
        row: dict[str, Any], provider: str, title: str
    ) -> dict[str, Any]:
        return {
            "episodes": [{**row, "tvshowid": 7}],
            "tvshows": [
                {"tvshowid": 7, "title": title, "uniqueid": {"tvdb": provider}}
            ],
        }

    def _alias_first_seed(self) -> tuple[dict[str, Any], Path, Path, str]:
        name = "Show.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Show", [name])
        self._migration_instance(torrent, 7)
        source = self.download / name
        alias = self.root / "native-library" / name
        alias.parent.mkdir()
        alias.symlink_to(source)
        key = self._save_exact_file_history(alias)
        self._reload()
        return torrent, source, alias, key

    def test_alias_first_history_freezes_source_and_original_library_path(
        self,
    ) -> None:
        torrent, source, alias, key = self._alias_first_seed()
        legacy = [
            asset
            for asset in self.catalog.state["items"][key]["assets"].values()
            if asset.get("legacy")
        ]
        self.assertEqual(len(legacy), 1)
        self.assertEqual(legacy[0]["source_path"], str(source))
        self.assertEqual(legacy[0]["library_path"], str(alias))
        for now in (102, 103):
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            self.assertEqual(self.rows(torrent)[0]["content_key"], key)
            self._assert_migration_progress(key, 731, 2)
            selected = self.catalog.select_manual_file(source)
            self.assertEqual(selected["content_key"], key)
            self.assertEqual(
                (selected["resume"]["position"], selected["resume"]["playcount"]),
                (731, 2),
            )
            self._reload()

    def test_alias_first_dangling_source_keeps_history_without_availability(
        self,
    ) -> None:
        torrent, source, alias, key = self._alias_first_seed()
        source.unlink()
        self.assertTrue(alias.is_symlink())
        self.assertFalse(alias.exists())
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        self.assertEqual(self.rows(torrent)[0]["content_key"], key)
        self._assert_migration_progress(key, 731, 2)
        self._assert_migration_manual_unavailable(source)
        self._reload()
        row = self._migration_episode(alias, "Show", position=731, count=2)
        writes = self._import_migration_rows({"episodes": [row]})
        self.assertEqual(writes, [])
        self.assertEqual(self.catalog.find_path(alias), key)
        self._assert_migration_progress(key, 731, 2)

    def test_retargeted_first_native_alias_cannot_transfer_saved_history(
        self,
    ) -> None:
        _original, source, alias, key = self._alias_first_seed()
        replacement = self.torrent(
            "b" * 40, "Replacement", ["replacement/Show.S01E01-E02.mkv"]
        )
        self._migration_instance(replacement, 8)
        new_path = self.download / replacement["files"][0]["name"]
        alias.unlink()
        alias.symlink_to(new_path)
        self.assertEqual(self.catalog.ingest([replacement], now=102)["errors"], [])
        new_key = self.rows(replacement)[0]["content_key"]
        self.assertNotEqual(new_key, key)
        self._assert_migration_progress(key, 731, 2)
        self.assertEqual(self.catalog.state["items"][new_key]["progress"], {})
        legacy = next(iter(self.catalog.state["items"][key]["assets"].values()))
        self.assertEqual(legacy["source_path"], str(source))
        self.assertFalse(
            self.media._identity.native_source_matches_path(legacy, new_path)
        )
        self._reload()
        self._assert_migration_progress(key, 731, 2)
        self.assertEqual(self.rows(replacement)[0]["content_key"], new_key)

        native = self._migration_episode(alias, "Show", position=731, count=2)
        controller, writes = self._controller({"episodes": [native]})
        try:
            counts = controller.import_library(restore=True)
        finally:
            controller.close()
        self.assertEqual(counts["episodes"], 0)
        self.assertEqual(writes, [])
        self.assertEqual(self.catalog.find_path(new_path), new_key)
        self.assertEqual(self.catalog.state["items"][new_key]["progress"], {})
        self._assert_migration_progress(key, 731, 2)
        self._reload()
        self.assertEqual(self.catalog.find_path(new_path), new_key)
        self.assertEqual(self.catalog.state["items"][new_key]["progress"], {})
        self._assert_migration_progress(key, 731, 2)

    def _seed_owned_mixed_native_assets(self) -> dict[str, Any]:
        combined = self.torrent("a" * 40, "Show", ["Show.S01E01-E02.mkv"])
        single = self.torrent("b" * 40, "Show", ["Show.S01E01.mkv"])
        self._migration_instance(combined, 7)
        self._migration_instance(single, 8)
        nfo = (
            "<episodedetails><title>Pilot</title><season>1</season><episode>1</episode>"
            '<uniqueid type="tvdb">10</uniqueid></episodedetails>'
        )
        for torrent in (combined, single):
            (self.download / torrent["files"][0]["name"]).with_suffix(
                ".nfo"
            ).write_text(nfo)

        def legacy_metadata(path, _relative, torrent, _source) -> dict[str, Any]:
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
        mixed_key = self.rows(single)[0]["content_key"]
        self.assertEqual(self.rows(combined)[0]["content_key"], mixed_key)
        rows = [
            self._provider_episode_row(
                self.download / "Show.S01E01.mkv", numbered=True, position=900, count=3
            ),
            self._provider_episode_row(
                self.download / "Show.S01E01-E02.mkv",
                numbered=False,
                position=731,
                count=2,
            ),
        ]
        with (
            patch.object(
                self.media._identity,
                "resolve_native_path_metadata",
                self._predecessor_native_resolution,
                create=True,
            ),
            patch.object(
                self.catalog,
                "resolve_path_metadata",
                side_effect=self._predecessor_path_metadata,
                create=True,
            ),
        ):
            writes = self._import_migration_rows({"episodes": rows}, restore=False)
        self.assertEqual(writes, [])
        self._assert_migration_progress(mixed_key, 900, 3)
        asset_key = "a" * 40 + ":0"
        asset = copy.deepcopy(
            self.catalog.state["items"][mixed_key]["assets"][asset_key]
        )
        self.assertIn("owned_link", asset)
        self.assertEqual(
            asset["torrent_instance"],
            self.media._torrent_module.asset_instance(combined),
        )
        record = self.catalog.state["torrents"][combined["hashString"]]
        instance = {
            field: record[field] for field in ("native_id", "daemon_epoch", "added_at")
        }
        self.assertEqual(
            instance,
            {"native_id": 7, "daemon_epoch": combined["_daemon_epoch"], "added_at": 10},
        )
        self.catalog.save()
        self._reload()
        return {
            "record_instance": instance,
            "combined": combined,
            "single": single,
            "mixed_key": mixed_key,
            "asset_key": asset_key,
            "asset": asset,
            "rows": rows,
        }

    def _assert_native_split_asset(self, case: dict[str, Any]) -> str:
        combined, single = case["combined"], case["single"]
        key = self.catalog.find_path(self.download / "Show.S01E01-E02.mkv")
        self.assertIsNotNone(key)
        self.assertNotEqual(key, case["mixed_key"])
        self.assertEqual(
            self.catalog.state["torrents"][combined["hashString"]]["file_keys"],
            {"0": key},
        )
        self.assertEqual(
            self.catalog.state["torrents"][single["hashString"]]["file_keys"],
            {"0": case["mixed_key"]},
        )
        record = self.catalog.state["torrents"][combined["hashString"]]
        self.assertEqual(
            {field: record[field] for field in case["record_instance"]},
            case["record_instance"],
        )
        assets = self.catalog.state["items"][key]["assets"]
        self.assertIn(case["asset_key"], assets)
        current = assets[case["asset_key"]]
        for field in (
            "owned_link",
            "torrent_instance",
            "source_path",
            "library_path",
            "completed_at",
        ):
            self.assertEqual(current[field], case["asset"][field], field)
        self.assertTrue(current["available"])
        self.assertFalse(current.get("superseded_by"))
        retired = self.catalog.state["items"][case["mixed_key"]]["assets"][
            "retired:" + case["asset_key"]
        ]
        self.assertFalse(retired["available"])
        self.assertEqual(retired["superseded_by"], key)
        self._assert_provider_pair(combined, single, imported=True)
        return key

    def _assert_native_first_split(self, *, reverse: bool) -> None:
        case = self._seed_owned_mixed_native_assets()
        rows = list(reversed(case["rows"])) if reverse else case["rows"]
        writes = self._import_migration_rows({"episodes": rows})
        self.assertEqual(writes, [])
        key = self._assert_native_split_asset(case)
        alias = Path(case["asset"]["library_path"])
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.resolve(), self.download / "Show.S01E01-E02.mkv")
        alias_row = self._provider_episode_row(
            alias, numbered=True, position=731, count=2
        )
        alias_row["episodeid"] = 2
        alias_rows = [case["rows"][0], alias_row]
        for now in (103, 104):
            self._reload()
            writes = self._import_migration_rows({"episodes": alias_rows})
            self.assertEqual(
                writes, [], "A current alias must never restore mixed 900/count3"
            )
            self.assertEqual(self.catalog.native_path_owner(alias), (key, False))
            self._assert_migration_progress(key, 731, 2)
            self._assert_native_split_asset(case)
            self.assertEqual(
                self.catalog.ingest([case["combined"], case["single"]], now=now)[
                    "errors"
                ],
                [],
            )
            self.assertEqual(self.rows(case["combined"])[0]["content_key"], key)
            self._assert_provider_pair(case["combined"], case["single"], imported=True)

    def test_native_first_split_moves_owned_asset_before_single_import(self) -> None:
        self._assert_native_first_split(reverse=True)

    def test_native_first_split_moves_owned_asset_after_single_import(self) -> None:
        self._assert_native_first_split(reverse=False)

    def test_saved_full_length_file_key_does_not_remerge_episode_provider(
        self,
    ) -> None:
        combined = self.torrent("a" * 40, "Show", ["Show.S01E01-E02.mkv"])
        single = self.torrent("b" * 40, "Show", ["Show.S01E01.mkv"])
        path = self.download / "Show.S01E01-E02.mkv"
        row = self._migration_episode(path, "Show", position=731, count=2)
        self.assertEqual(self._import_migration_rows({"episodes": [row]}), [])
        key = self.catalog.find_path(path)
        self.assertTrue(key.startswith("file:"))
        self.assertEqual(len(key), len("file:") + 64)
        enriched = self._provider_episode_row(
            path, numbered=False, position=731, count=2
        )
        with (
            patch.object(
                self.media._identity,
                "resolve_native_path_metadata",
                self._predecessor_native_resolution,
                create=True,
            ),
            patch.object(
                self.catalog,
                "resolve_path_metadata",
                side_effect=self._predecessor_path_metadata,
                create=True,
            ),
        ):
            self.assertEqual(
                self._import_migration_rows({"episodes": [enriched]}, restore=False),
                [],
            )
        self.assertEqual(
            self.media._identity.content_ids(self.catalog.state["items"][key]),
            {"tvdb": "10"},
        )
        (self.download / "Show.S01E01.mkv").with_suffix(".nfo").write_text(
            "<episodedetails><title>Pilot</title><season>1</season><episode>1</episode>"
            '<uniqueid type="tvdb">10</uniqueid></episodedetails>'
        )
        self._reload()
        for now in (103, 104):
            self.assertEqual(
                self.catalog.ingest([combined, single], now=now)["errors"], []
            )
            current = self.rows(combined)[0]
            self.assertEqual(current["content_key"], key)
            self.assertTrue(current["ambiguous"])
            self.assertEqual(self.media._identity.content_ids(current), {})
            self.assertNotEqual(self.rows(single)[0]["content_key"], key)
            self._assert_migration_progress(key, 731, 2)
            self._reload()
        rows = [
            self._provider_episode_row(
                self.download / "Show.S01E01.mkv", numbered=True, position=900, count=3
            ),
            enriched,
        ]
        self.assertEqual(self._import_migration_rows({"episodes": rows}), [])
        self._assert_provider_pair(combined, single, imported=True)

    def test_identified_movie_file_key_cannot_lend_history_to_combined_series(
        self,
    ) -> None:
        name = "Capture.S01E01-E02.mkv"
        self.torrent("a" * 40, "Capture", [name])
        path = self.download / name
        key = self._save_exact_file_history(path)
        movie = self._movie_row(path, path.stem)
        movie["uniqueid"] = {"tmdb": "7"}
        self.assertEqual(self._import_migration_rows({"movies": [movie]}), [])
        self.assertEqual(self.catalog.find_path(path), key)
        identified = self.catalog.state["items"][key]
        self.assertEqual(identified["media_type"], "movies")
        self.assertEqual(self.media._identity.content_ids(identified), {"tmdb": "7"})
        self._reload()
        row = self._migration_episode(path, "Different Show", native_id=3)
        writes = self._import_migration_rows({"episodes": [row]})
        current = self.catalog.find_path(path)
        self.assertNotEqual(current, key)
        self.assertEqual(self.catalog.state["items"][current]["media_type"], "series")
        self._assert_migration_progress(current, 0, 0)
        self._assert_migration_progress(key, 731, 2)
        self.assertEqual(writes, [])

    def test_providerless_native_show_replacement_does_not_borrow_history(
        self,
    ) -> None:
        name = "Capture.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Capture", [name])
        self._migration_instance(torrent, 7)
        path = self.download / name
        original = self._migration_episode(path, "Show A", position=731, count=2)
        self.assertEqual(self._import_migration_rows({"episodes": [original]}), [])
        first_key = self.catalog.find_path(path)
        self._reload()
        replacement = self._migration_episode(path, "Show B", native_id=3)
        self.assertEqual(self._import_migration_rows({"episodes": [replacement]}), [])
        new_key = self.catalog.find_path(path)
        self.assertNotEqual(new_key, first_key)
        self._assert_migration_progress(first_key, 731, 2)
        self._assert_migration_progress(new_key, 0, 0)
        for now in (103, 104):
            self._reload()
            self.assertEqual(
                self._import_migration_rows({"episodes": [replacement]}), []
            )
            self.assertEqual(self.catalog.find_path(path), new_key)
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            self.assertEqual(self.rows(torrent)[0]["content_key"], new_key)
            self.assertEqual(self.rows(torrent)[0]["show_title"], "Show B")
            self._assert_migration_progress(first_key, 731, 2)
            self._assert_migration_progress(new_key, 0, 0)

    def test_strong_show_identity_survives_localization_and_later_missing_ids(
        self,
    ) -> None:
        name = "Capture.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Capture", [name])
        self._migration_instance(torrent, 7)
        path = self.download / name
        original = self._migration_episode(path, "Original Show", position=731, count=2)
        self.assertEqual(
            self._import_migration_rows(
                self._migration_show_rows(original, "42", "Original Show")
            ),
            [],
        )
        key = self.catalog.find_path(path)
        localized = self._migration_episode(
            path, "Локализованное шоу", position=731, count=2
        )
        self._reload()
        self.assertEqual(
            self._import_migration_rows(
                self._migration_show_rows(localized, "42", "Локализованное шоу")
            ),
            [],
        )
        self.assertEqual(self.catalog.find_path(path), key)
        self._reload()
        self.assertEqual(self._import_migration_rows({"episodes": [localized]}), [])
        self.assertEqual(self.catalog.find_path(path), key)
        self.assertEqual(
            self.media._identity.show_ids(self.catalog.state["items"][key]),
            {"tvdb": "42"},
        )
        for now in (103, 104):
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            item = self.rows(torrent)[0]
            self.assertEqual(item["content_key"], key)
            self.assertEqual(item["show_title"], "Локализованное шоу")
            self.assertEqual(self.media._identity.show_ids(item), {"tvdb": "42"})
            self._assert_migration_progress(key, 731, 2)
            self._reload()

    def test_combined_show_identity_returns_to_a_after_b_and_third_show(
        self,
    ) -> None:
        name = "Capture.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Capture", [name])
        self._migration_instance(torrent, 7)
        path = self.download / name
        keys = {}
        for step, (title, provider, position, count) in enumerate(
            (
                ("Show A", "101", 731, 2),
                ("Show B", "202", 19, 0),
                ("Show A", "101", 731, 2),
                ("Show C", "303", 37, 1),
                ("Show A", "101", 731, 2),
            ),
            start=1,
        ):
            row = self._migration_episode(
                path, title, native_id=step + 10, position=position, count=count
            )
            writes = self._import_migration_rows(
                self._migration_show_rows(row, provider, title)
            )
            self.assertEqual(writes, [])
            key = self.catalog.find_path(path)
            if title in keys:
                self.assertEqual(key, keys[title])
            else:
                self.assertNotIn(key, keys.values())
                keys[title] = key
            self._assert_migration_progress(key, position, count)
            self._reload()
        self.assertEqual(len(keys), 3)
        self._assert_migration_progress(keys["Show A"], 731, 2)
        self._assert_migration_progress(keys["Show B"], 19, 0)
        self._assert_migration_progress(keys["Show C"], 37, 1)
        self.assertEqual(self.catalog.ingest([torrent], now=106)["errors"], [])
        self.assertEqual(self.rows(torrent)[0]["content_key"], keys["Show A"])
        self._assert_migration_progress(keys["Show A"], 731, 2)

    def _saved_combined_relocation(self) -> tuple[dict[str, Any], Path, str]:
        name = "Show.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Show", [name])
        self._migration_instance(torrent, 7)
        path = self.download / name
        key = self._save_exact_file_history(path)
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        self.assertEqual(self.rows(torrent)[0]["content_key"], key)
        self._reload()
        return torrent, path, key

    def _assert_migration_manual_unavailable(self, path: Path) -> None:
        try:
            self.catalog.select_manual_file(path)
        except self.media.MediaError as error:
            self.assertEqual(str(error), "manual_file_unavailable")
        else:
            self.fail("Unverified or missing file became manually selectable")

    def _move_combined_fixture(
        self, torrent: dict[str, Any], old_path: Path
    ) -> tuple[dict[str, Any], Path]:
        folder = self.root / "relocated"
        folder.mkdir()
        new_path = folder / old_path.name
        old_path.rename(new_path)
        moved = copy.deepcopy(torrent)
        moved["downloadDir"] = str(folder)
        return moved, new_path

    def test_verified_combined_relocation_retains_history_across_reload(self) -> None:
        torrent, old_path, key = self._saved_combined_relocation()
        moved, new_path = self._move_combined_fixture(torrent, old_path)
        asset = self.catalog.state["items"][key]["assets"]["a" * 40 + ":0"]
        self.assertTrue(
            self.media._torrent_module.verified_asset_relocation(asset, moved, new_path)
        )
        for now in (103, 104):
            self.assertEqual(self.catalog.ingest([moved], now=now)["errors"], [])
            self.assertEqual(self.rows(moved)[0]["content_key"], key)
            self._assert_migration_progress(key, 731, 2)
            selection = self.catalog.select_manual_file(new_path)
            self.assertEqual(selection["content_key"], key)
            self.assertEqual(
                (selection["resume"]["position"], selection["resume"]["playcount"]),
                (731, 2),
            )
            self._reload()
        row = self._migration_episode(new_path, "Show", position=731, count=2)
        self.assertEqual(self._import_migration_rows({"episodes": [row]}), [])
        self.assertEqual(self.catalog.find_path(new_path), key)
        self._assert_migration_progress(key, 731, 2)

    def _assert_unverified_move_has_no_history(self, *, incomplete: bool) -> None:
        torrent, old_path, key = self._saved_combined_relocation()
        moved, new_path = self._move_combined_fixture(torrent, old_path)
        if incomplete:
            moved["files"][0]["bytesCompleted"] = 0
            moved["fileStats"][0]["bytesCompleted"] = 0
        else:
            moved["id"] = 8
            moved["addedDate"] = 20
        asset = self.catalog.state["items"][key]["assets"]["a" * 40 + ":0"]
        self.assertFalse(
            self.media._torrent_module.verified_asset_relocation(asset, moved, new_path)
        )
        self.assertEqual(self.catalog.ingest([moved], now=103)["errors"], [])
        new_key = self.rows(moved)[0]["content_key"]
        self.assertNotEqual(new_key, key)
        self.assertEqual(self.catalog.state["items"][new_key]["progress"], {})
        self._assert_migration_progress(key, 731, 2)
        if incomplete:
            self._assert_migration_manual_unavailable(new_path)
        else:
            self.assertEqual(self.catalog.select_manual_file(new_path)["resume"], {})
        self._reload()
        self.assertEqual(self.rows(moved)[0]["content_key"], new_key)
        self._assert_migration_progress(key, 731, 2)

    def test_incomplete_combined_move_does_not_borrow_old_history(self) -> None:
        self._assert_unverified_move_has_no_history(incomplete=True)

    def test_new_torrent_incarnation_move_does_not_borrow_old_history(self) -> None:
        self._assert_unverified_move_has_no_history(incomplete=False)

    def test_saved_unanchored_native_alias_refuses_retargeted_history(self) -> None:
        old = self.torrent("a" * 40, "Show", ["old/Show.S01E01-E02.mkv"])
        replacement = self.torrent("b" * 40, "Show", ["new/Show.S01E01-E02.mkv"])
        old_path = self.download / old["files"][0]["name"]
        new_path = self.download / replacement["files"][0]["name"]
        alias = self.root / "native-library" / "Show.S01E01-E02.mkv"
        alias.parent.mkdir()
        alias.symlink_to(old_path)
        row = self._migration_episode(alias, "Show", position=731, count=2)
        with (
            patch.object(
                self.media._identity,
                "resolve_native_path_metadata",
                self._predecessor_native_resolution,
                create=True,
            ),
            patch.object(
                self.catalog,
                "resolve_path_metadata",
                side_effect=self._predecessor_path_metadata,
                create=True,
            ),
        ):
            self.assertEqual(
                self._import_migration_rows({"episodes": [row]}, restore=False), []
            )
        self.assertEqual(len(self.catalog.state["items"]), 1)
        key = next(iter(self.catalog.state["items"]))
        expected_legacy = {
            "source_path": str(alias),
            "library_path": str(alias),
            "torrent_hash": "",
            "torrent_name": "Kodi",
            "file_index": 0,
            "completed_at": 0,
            "available": False,
            "legacy": True,
        }
        self.catalog.save()
        self._reload()
        self.assertEqual(
            list(self.catalog.state["items"][key]["assets"].values()),
            [expected_legacy],
        )
        self._assert_migration_progress(key, 731, 2)
        alias.unlink()
        alias.symlink_to(new_path)
        self.assertTrue(old_path.is_file())
        self.assertTrue(new_path.is_file())
        self.assertEqual(alias.resolve(), new_path)
        saved = copy.deepcopy(self.catalog.state["items"][key])
        incoming = self._migration_episode(alias, "Show")
        unrelated = self.torrent("c" * 40, "Other Show", ["Other.S01E03.mkv"])
        other_path = self.download / unrelated["files"][0]["name"]
        valid = self._migration_episode(
            other_path, "Other Show", native_id=9, position=19
        )
        controller, writes = self._controller({"episodes": [incoming, valid]})
        try:
            result = controller.import_library(restore=True)
        finally:
            controller.close()
        self.assertEqual(writes, [])
        self.assertEqual(self.catalog.state["items"][key], saved)
        self.assertEqual(result["episodes"], 1)
        other_key = self.catalog.find_path(other_path)
        self.assertIsNotNone(other_key)
        self.assertNotEqual(other_key, key)
        self._assert_migration_progress(other_key, 19, 0)
        self._reload()
        self._assert_migration_progress(key, 731, 2)
        self._assert_migration_progress(other_key, 19, 0)

    def test_instanceless_old_snapshot_cannot_move_current_known_asset(self) -> None:
        original, old_path, old_key = self._saved_combined_relocation()
        current = self.torrent("a" * 40, "Show B", ["new/Show.B.S01E01-E02.mkv"])
        self._migration_instance(current, 8)
        current["addedDate"] = 20
        new_path = self.download / current["files"][0]["name"]
        row = self._migration_episode(
            new_path, "Show B", native_id=3, position=900, count=3
        )
        self.assertEqual(self._import_migration_rows({"episodes": [row]}), [])
        current_key = self.catalog.find_path(new_path)
        self.assertNotEqual(current_key, old_key)
        self.assertEqual(self.catalog.ingest([current], now=103)["errors"], [])
        asset_key = "a" * 40 + ":0"
        instance = self.media._torrent_module.asset_instance(current)
        self.assertIsNotNone(instance)
        self.assertEqual(
            self.catalog.state["items"][current_key]["assets"][asset_key][
                "torrent_instance"
            ],
            instance,
        )
        self.assertIn(
            "retired:" + asset_key, self.catalog.state["items"][old_key]["assets"]
        )
        self.assertEqual(
            self.media._torrent_module.retired_snapshot_owner(
                self.catalog.state["items"], asset_key, original, old_path
            ),
            current_key,
        )
        self._reload()
        self._assert_migration_progress(old_key, 731, 2)
        self._assert_migration_progress(current_key, 900, 3)
        stale = copy.deepcopy(original)
        stale.pop("_daemon_epoch")
        self.assertIsNone(self.media._torrent_module.asset_instance(stale))
        self.assertTrue(old_path.is_file())
        result = self.catalog.ingest([stale], now=104)
        self.assertEqual(result["errors"], ["MediaError"])
        for _ in range(2):
            active = self.catalog.state["items"][current_key]["assets"][asset_key]
            self.assertEqual(active["source_path"], str(new_path))
            self.assertEqual(active["torrent_instance"], instance)
            self.assertTrue(active["available"])
            self.assertNotIn(asset_key, self.catalog.state["items"][old_key]["assets"])
            self.assertEqual(self.catalog.find_path(new_path), current_key)
            self._assert_migration_progress(old_key, 731, 2)
            self._assert_migration_progress(current_key, 900, 3)
            self._reload()

    def _assert_observed_combined_alias_keeps_native_history(
        self, *, reverse: bool
    ) -> None:
        source = self.download / "capture.mkv"
        source.write_bytes(b"fixture-video")
        single = self.download / "Show.S01E01.mkv"
        single.write_bytes(b"fixture-video")
        alias = self.root / "native-library" / "Show.S01E01-E02.mkv"
        alias.parent.mkdir()
        alias.symlink_to(source)
        combined_row = self._provider_episode_row(
            alias, numbered=True, position=731, count=2
        )
        combined_row.update(
            episodeid=2,
            title=alias.stem,
            lastplayed="2026-01-01 12:00:00",
        )
        single_row = self._provider_episode_row(
            single, numbered=True, position=900, count=3
        )
        rows = [combined_row, single_row]
        if reverse:
            rows.reverse()
        keys = []
        for _attempt in range(2):
            writes = self._import_migration_rows({"episodes": rows})
            combined_key = self.catalog.find_path(alias)
            single_key = self.catalog.find_path(single)
            self.assertIsNotNone(combined_key)
            self.assertIsNotNone(single_key)
            self.assertNotEqual(combined_key, single_key)
            self.assertEqual(self.catalog.find_path(source), combined_key)
            self._assert_migration_progress(combined_key, 731, 2)
            self._assert_migration_progress(single_key, 900, 3)
            item = self.catalog.state["items"][combined_key]
            self.assertTrue(item["ambiguous"])
            self.assertEqual(self.media._identity.content_ids(item), {})
            aliases = [
                asset
                for asset in item["assets"].values()
                if asset.get("library_path") == str(alias)
            ]
            self.assertEqual(len(aliases), 1)
            self.assertEqual(aliases[0]["source_path"], str(source))
            self.assertEqual(writes, [])
            keys.append((combined_key, single_key))
            self._reload()
        self.assertEqual(keys[0], keys[1])

    def test_observed_combined_alias_before_single_keeps_native_history(self) -> None:
        self._assert_observed_combined_alias_keeps_native_history(reverse=False)

    def test_observed_combined_alias_after_single_keeps_native_history(self) -> None:
        self._assert_observed_combined_alias_keeps_native_history(reverse=True)

    @staticmethod
    def _write_review_show_nfo(
        path: Path, title: str, providers: dict[str, str]
    ) -> None:
        ids = "".join(
            f'<uniqueid type="{provider}">{value}</uniqueid>'
            for provider, value in providers.items()
        )
        (path.parent / "tvshow.nfo").write_text(
            f"<tvshow><title>{title}</title>{ids}</tvshow>"
        )

    def _review_replacement_torrents(
        self, case: int, *, prior_ids: bool, replacement_ids: bool
    ) -> tuple[dict[str, Any], dict[str, Any], Path, str]:
        relative = f"replacement-{case}/Capture.S01E01-E02.mkv"
        first = self.torrent(f"{case * 2 + 1:x}" * 40, "Show A", [relative])
        self._migration_instance(first, case * 2 + 7)
        path = self.download / relative
        self._write_review_show_nfo(
            path, "Show A", {"tvdb": "101"} if prior_ids else {}
        )
        self.assertEqual(self.catalog.ingest([first], now=100)["errors"], [])
        item = self.rows(first)[0]
        self.assertEqual(item["show_title"], "Show A")
        self.assertEqual(
            self.media._identity.show_ids(item), {"tvdb": "101"} if prior_ids else {}
        )
        key = item["content_key"]
        self.catalog.progress(key, position=731, total=2400, playcount=2, now=101)
        self._reload()
        second = self.torrent(f"{case * 2 + 2:x}" * 40, "Show B", [relative])
        self._migration_instance(second, case * 2 + 8)
        second["addedDate"] = 20
        if replacement_ids:
            self._write_review_show_nfo(path, "Show B", {"tvdb": "202"})
        else:
            (path.parent / "tvshow.nfo").unlink()
        self._assert_migration_progress(key, 731, 2)
        return first, second, path, key

    def test_different_hash_preallocation_retires_old_combined_availability(
        self,
    ) -> None:
        first, second, path, old_key = self._review_replacement_torrents(
            0, prior_ids=True, replacement_ids=True
        )
        second["files"][0]["bytesCompleted"] = 0
        second["fileStats"][0]["bytesCompleted"] = 0
        second.update(status=4, doneDate=0)
        self.assertEqual(path.stat().st_size, second["files"][0]["length"])
        result = self.catalog.ingest([second], now=102)
        self._assert_migration_manual_unavailable(path)
        self.assertEqual(result["errors"], [])
        current = self.rows(second)[0]
        new_key = current["content_key"]
        self.assertNotEqual(new_key, old_key)
        self.assertEqual(self.catalog.find_path(path), new_key)
        old_asset = self.catalog.state["items"][old_key]["assets"][
            first["hashString"] + ":0"
        ]
        self.assertFalse(old_asset["available"])
        self.assertTrue(
            old_asset.get("superseded_by") or old_asset.get("superseded_asset_id")
        )
        current_asset = current["assets"][second["hashString"] + ":0"]
        self.assertFalse(current_asset["available"])
        self.assertTrue(current_asset["known_incomplete"])
        self.assertEqual(current["progress"], {})
        self._assert_migration_progress(old_key, 731, 2)
        self._reload()
        self._assert_migration_manual_unavailable(path)
        second["files"][0]["bytesCompleted"] = second["files"][0]["length"]
        second["fileStats"][0]["bytesCompleted"] = second["files"][0]["length"]
        second.update(status=6, doneDate=104)
        for now in (104, 105):
            self.assertEqual(self.catalog.ingest([second], now=now)["errors"], [])
            current = self.rows(second)[0]
            self.assertEqual(current["content_key"], new_key)
            self.assertEqual(current["show_title"], "Show B")
            self.assertEqual(self.media._identity.show_ids(current), {"tvdb": "202"})
            self.assertEqual(current["progress"], {})
            selected = self.catalog.select_manual_file(path)
            self.assertEqual(selected["content_key"], new_key)
            self.assertEqual(selected["resume"], {})
            self._assert_migration_progress(old_key, 731, 2)
            self._reload()

    def test_weak_title_different_hash_cannot_reuse_prior_combined_show(self) -> None:
        for case, prior_ids in enumerate((False, True), start=1):
            with self.subTest(prior_show_provider_ids=prior_ids):
                _first, second, path, old_key = self._review_replacement_torrents(
                    case, prior_ids=prior_ids, replacement_ids=False
                )
                self.assertEqual(self.catalog.ingest([second], now=102)["errors"], [])
                new_key = self.rows(second)[0]["content_key"]
                self.assertNotEqual(new_key, old_key)
                for now in (103, 104):
                    self._reload()
                    self.assertEqual(
                        self.catalog.ingest([second], now=now)["errors"], []
                    )
                    current = self.rows(second)[0]
                    self.assertEqual(current["content_key"], new_key)
                    self.assertEqual(current["show_title"], "Show B")
                    self.assertEqual(self.media._identity.show_ids(current), {})
                    self.assertEqual(current["progress"], {})
                    self.assertEqual(self.catalog.find_path(path), new_key)
                    selected = self.catalog.select_manual_file(path)
                    self.assertEqual(selected["content_key"], new_key)
                    self.assertEqual(selected["resume"], {})
                    self._assert_migration_progress(old_key, 731, 2)
                    self.assertEqual(
                        self.catalog.state["items"][old_key]["show_title"], "Show A"
                    )

    def test_local_show_correction_keeps_unrelated_native_row_durable(self) -> None:
        path = self.download / "Capture.S01E01-E02.mkv"
        path.write_bytes(b"fixture-video")
        self._write_review_show_nfo(path, "Show A", {"tvdb": "101"})
        self.assertEqual(self.catalog.add_local([path], "series")["errors"], [])
        old_key = self.catalog.find_path(path)
        self.assertIsNotNone(old_key)
        local_asset = next(
            asset
            for asset in self.catalog.state["items"][old_key]["assets"].values()
            if asset.get("manual_local")
        )
        self.assertIsNone(local_asset.get("torrent_instance"))
        self.catalog.progress(old_key, position=731, total=2400, playcount=2, now=101)
        self._reload()
        correction = self._migration_episode(path, "Show B")
        rows = self._migration_show_rows(correction, "202", "Show B")
        other_path = self.download / "Other.Show.S01E01.mkv"
        other_path.write_bytes(b"fixture-video")
        other = self._provider_episode_row(
            other_path, numbered=True, position=19, count=0
        )
        other.update(
            episodeid=3,
            tvshowid=8,
            showtitle="Other Show",
            uniqueid={"tvdb": "999"},
        )
        rows["episodes"].append(other)
        rows["tvshows"].append(
            {"tvshowid": 8, "title": "Other Show", "uniqueid": {"tvdb": "303"}}
        )
        controller, writes = self._controller(rows)
        try:
            counts = controller.import_library(restore=True)
        finally:
            controller.close()
        self.assertEqual(counts["episodes"], 1)
        self.assertEqual(writes, [])
        self.assertEqual(self.catalog.find_path(path), old_key)
        other_key = self.catalog.find_path(other_path)
        self.assertIsNotNone(other_key)
        self.assertNotEqual(other_key, old_key)
        self._assert_migration_progress(other_key, 19, 0)
        self._assert_migration_progress(old_key, 731, 2)
        self._reload()
        self.assertEqual(self.catalog.find_path(other_path), other_key)
        self.assertEqual(self.catalog.find_path(path), old_key)
        self._assert_migration_progress(other_key, 19, 0)
        self._assert_migration_progress(old_key, 731, 2)

    def test_two_verified_combined_relocations_retain_original_native_history(
        self,
    ) -> None:
        torrent, path, key = self._saved_combined_relocation()
        original_path = path
        for step in (1, 2):
            directory = self.root / f"verified-move-{step}"
            directory.mkdir()
            new_path = directory / path.name
            path.rename(new_path)
            moved = copy.deepcopy(torrent)
            moved["downloadDir"] = str(directory)
            asset = self.catalog.state["items"][key]["assets"]["a" * 40 + ":0"]
            self.assertTrue(
                self.media._torrent_module.verified_asset_relocation(
                    asset, moved, new_path
                )
            )
            for now in (102 + step * 2, 103 + step * 2):
                self.assertEqual(self.catalog.ingest([moved], now=now)["errors"], [])
                self.assertEqual(self.rows(moved)[0]["content_key"], key)
                self._assert_migration_progress(key, 731, 2)
                selected = self.catalog.select_manual_file(new_path)
                self.assertEqual(selected["content_key"], key)
                self.assertEqual(
                    (selected["resume"]["position"], selected["resume"]["playcount"]),
                    (731, 2),
                )
                self._reload()
            torrent, path = moved, new_path
        legacy_paths = {
            asset["source_path"]
            for asset in self.catalog.state["items"][key]["assets"].values()
            if asset.get("legacy")
        }
        self.assertIn(str(original_path), legacy_paths)
        row = self._migration_episode(path, "Show", position=731, count=2)
        self.assertEqual(self._import_migration_rows({"episodes": [row]}), [])
        self.assertEqual(self.catalog.find_path(path), key)
        self._assert_migration_progress(key, 731, 2)

    def test_combined_show_provider_bridge_reconciles_next_episode(self) -> None:
        first = self.torrent("a" * 40, "Show", ["group-a/Show.S01E02.mkv"])
        second = self.torrent(
            "b" * 40,
            "Show",
            ["group-b/Show.S01E01.mkv", "group-b/Show.S01E03.mkv"],
        )
        self._write_review_show_nfo(
            self.download / first["files"][0]["name"], "Show", {"tvdb": "42"}
        )
        self._write_review_show_nfo(
            self.download / second["files"][0]["name"], "Show", {"tmdb": "99"}
        )
        second["doneDate"] = 200
        self.assertEqual(self.catalog.ingest([first, second], now=200)["errors"], [])
        watched = self.rows(first)[0]
        self.assertEqual(watched["episode"], 2)
        self.assertNotEqual(watched["show_key"], self.rows(second)[0]["show_key"])
        watched_key = watched["content_key"]
        self.catalog.progress(watched_key, position=0, total=2400, playcount=1, now=201)
        path = self.download / "bridge" / "Show.S01E01-E02.mkv"
        path.parent.mkdir()
        path.write_bytes(b"fixture-video")
        row = self._migration_episode(path, "Show")
        rows = {
            "episodes": [{**row, "tvshowid": 7}],
            "tvshows": [
                {
                    "tvshowid": 7,
                    "title": "Show",
                    "uniqueid": {"tvdb": "42", "tmdb": "99"},
                }
            ],
        }
        self.assertEqual(self._import_migration_rows(rows), [])
        for _attempt in range(2):
            numbered = self.rows(first) + self.rows(second)
            combined = self.catalog.state["items"][self.catalog.find_path(path)]
            self.assertEqual(
                {item["show_key"] for item in [*numbered, combined]},
                {combined["show_key"]},
            )
            for item in [*numbered, combined]:
                self.assertEqual(
                    self.media._identity.show_ids(item), {"tvdb": "42", "tmdb": "99"}
                )
            self._assert_migration_progress(watched_key, 0, 1)
            selected = self.catalog.select("series", next_episode=True)
            self.assertEqual(
                self.catalog.state["items"][selected["content_key"]]["episode"], 3
            )
            self._reload()

    def test_deleted_native_alias_uses_frozen_source_history(self) -> None:
        torrent, source, alias, key = self._alias_first_seed()
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        self.assertEqual(self.rows(torrent)[0]["content_key"], key)
        alias.unlink()
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())
        self.assertTrue(source.exists())
        self._reload()
        self.assertEqual(self.catalog.native_path_owner(alias), (key, False))
        row = self._migration_episode(alias, "Show", position=731, count=2)
        for _attempt in range(2):
            self.assertEqual(self._import_migration_rows({"episodes": [row]}), [])
            self.assertEqual(self.catalog.find_path(alias), key)
            self.assertEqual(self.catalog.find_path(source), key)
            self.assertEqual(len(self.catalog.state["items"]), 1)
            self._assert_migration_progress(key, 731, 2)
            selected = self.catalog.select_manual_file(source)
            self.assertEqual(selected["content_key"], key)
            self.assertEqual(
                (selected["resume"]["position"], selected["resume"]["playcount"]),
                (731, 2),
            )
            self._reload()

    def test_repeated_native_combined_without_show_evidence_keeps_identity(
        self,
    ) -> None:
        path = self.download / "Capture.S01E01-E02.mkv"
        path.write_bytes(b"fixture-video")
        row = self._migration_episode(path, "", position=731, count=2)
        row.pop("showtitle")
        keys = []
        for _attempt in range(3):
            self.assertEqual(self._import_migration_rows({"episodes": [row]}), [])
            key = self.catalog.find_path(path)
            self.assertIsNotNone(key)
            keys.append(key)
            self._assert_migration_progress(key, 731, 2)
            self._reload()
        self.assertEqual(len(set(keys)), 1)
        self.assertEqual(len(self.catalog.state["items"]), 1)
        self.assertEqual(
            self.media._identity.show_ids(self.catalog.state["items"][key]), {}
        )
        self._assert_migration_progress(key, 731, 2)

    def test_native_destination_before_verified_relocation_keeps_one_owner(
        self,
    ) -> None:
        name = "Show.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Show", [name])
        self._migration_instance(torrent, 7)
        old_path = self.download / name
        # Match the ID-free projection returned by file_history_row.
        history = {
            "file": str(old_path),
            "playcount": 2,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 731, "total": 2400},
        }
        controller, writes = self._controller({})
        try:
            controller.import_file_history([history])
        finally:
            controller.close()
        self.assertEqual(writes, [])
        key = self.catalog.find_path(old_path)
        self.assertIsNotNone(key)
        self._assert_migration_progress(key, 731, 2)
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        self.assertEqual(self.rows(torrent)[0]["content_key"], key)
        self._reload()
        moved, new_path = self._move_combined_fixture(torrent, old_path)
        asset = self.catalog.state["items"][key]["assets"]["a" * 40 + ":0"]
        self.assertTrue(
            self.media._torrent_module.verified_asset_relocation(asset, moved, new_path)
        )
        row = self._migration_episode(new_path, "Show", position=731, count=2)
        self.assertEqual(self._import_migration_rows({"episodes": [row]}), [])
        destination_key = self.catalog.find_path(new_path)
        self.assertIsNotNone(destination_key)
        self.assertNotEqual(destination_key, key)
        self._assert_migration_progress(key, 731, 2)
        self._assert_migration_progress(destination_key, 731, 2)
        for now in (103, 104):
            self.assertEqual(self.catalog.ingest([moved], now=now)["errors"], [])
            self.assertEqual(self.rows(moved)[0]["content_key"], key)
            self.assertEqual(self.catalog.find_path(new_path), key)
            self._assert_migration_progress(key, 731, 2)
            selected = self.catalog.select_manual_file(new_path)
            self.assertEqual(selected["content_key"], key)
            self.assertEqual(
                (selected["resume"]["position"], selected["resume"]["playcount"]),
                (731, 2),
            )
            available = [
                asset
                for item in self.catalog.state["items"].values()
                for asset in item["assets"].values()
                if asset.get("torrent_hash") == torrent["hashString"]
                and asset.get("available")
                and not asset.get("superseded_by")
                and not asset.get("superseded_asset_id")
            ]
            self.assertEqual(len(available), 1)
            self.assertEqual(available[0]["source_path"], str(new_path))
            observed_paths = {
                observed["file"]
                for observed in self.catalog.state["items"][key][
                    "native_observations"
                ].values()
            }
            self.assertTrue({str(old_path), str(new_path)} <= observed_paths)
            self._reload()

    def _save_id_free_review_history(self, path: Path) -> str:
        history = {
            "file": str(path),
            "playcount": 2,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 731, "total": 2400},
        }
        controller, writes = self._controller({})
        try:
            controller.import_file_history([history])
        finally:
            controller.close()
        self.assertEqual(writes, [])
        key = self.catalog.find_path(path)
        self.assertIsNotNone(key)
        self._assert_migration_progress(key, 731, 2)
        return key

    def test_recorded_combined_alias_survives_numbered_native_raw_target(
        self,
    ) -> None:
        self._assert_observed_combined_alias_keeps_native_history(reverse=False)
        source = self.download / "capture.mkv"
        single = self.download / "Show.S01E01.mkv"
        key = self.catalog.find_path(source)
        single_key = self.catalog.find_path(single)
        combined_row = self._provider_episode_row(
            source, numbered=True, position=731, count=2
        )
        combined_row.update(
            episodeid=2, title=source.stem, lastplayed="2026-01-01 12:00:00"
        )
        rows = [
            combined_row,
            self._provider_episode_row(single, numbered=True, position=900, count=3),
        ]
        self.assertEqual(self._import_migration_rows({"episodes": rows}), [])
        self.assertEqual(self.catalog.find_path(source), key)
        self.assertEqual(self.catalog.find_path(single), single_key)
        self.assertNotEqual(key, single_key)
        item = self.catalog.state["items"][key]
        self.assertTrue(item["ambiguous"])
        self.assertEqual(self.media._identity.content_ids(item), {})
        self._assert_migration_progress(key, 731, 2)
        self._assert_migration_progress(single_key, 900, 3)
        self._reload()
        self.assertEqual(self.catalog.find_path(source), key)
        self._assert_migration_progress(key, 731, 2)

    def test_recorded_combined_alias_survives_numbered_torrent_raw_target(
        self,
    ) -> None:
        combined = self.torrent("a" * 40, "Show", ["Show.S01E01.mkv"])
        single = self.torrent("b" * 40, "Show", ["separate/Show.S01E01.mkv"])
        self._migration_instance(combined, 7)
        self._migration_instance(single, 8)
        source = self.download / "Show.S01E01.mkv"
        single_path = self.download / "separate/Show.S01E01.mkv"
        alias = self.root / "native-library" / "Show.S01E01-E02.mkv"
        alias.parent.mkdir()
        alias.symlink_to(source)
        combined_row = self._provider_episode_row(
            alias, numbered=True, position=731, count=2
        )
        combined_row.update(
            episodeid=2, title=alias.stem, lastplayed="2026-01-01 12:00:00"
        )
        single_row = self._provider_episode_row(
            single_path, numbered=True, position=900, count=3
        )
        self.assertEqual(
            self._import_migration_rows({"episodes": [combined_row, single_row]}), []
        )
        key = self.catalog.find_path(source)
        single_key = self.catalog.find_path(single_path)
        self.assertIsNotNone(key)
        self.assertNotEqual(key, single_key)
        nfo = (
            "<episodedetails><title>Pilot</title><season>1</season><episode>1</episode>"
            '<uniqueid type="tvdb">10</uniqueid></episodedetails>'
        )
        for path in (source, single_path):
            path.with_suffix(".nfo").write_text(nfo)
        for now in (103, 104):
            self._reload()
            self.assertEqual(
                self.catalog.ingest([combined, single], now=now)["errors"], []
            )
            item = self.rows(combined)[0]
            self.assertEqual(item["content_key"], key)
            self.assertTrue(item["ambiguous"])
            self.assertEqual(self.media._identity.content_ids(item), {})
            self.assertEqual(self.rows(single)[0]["content_key"], single_key)
            self._assert_migration_progress(key, 731, 2)
            self._assert_migration_progress(single_key, 900, 3)
            try:
                self.catalog.select("series", torrent_hash=combined["hashString"])
            except self.media.MediaError as error:
                self.assertEqual(str(error), "no_completed_media")
            else:
                self.fail("A recorded combined alias became automatically selectable")

    def test_relocation_destination_key_survives_reload_and_final_capture(
        self,
    ) -> None:
        name = "Show.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Show", [name])
        self._migration_instance(torrent, 7)
        old_path = self.download / name
        key = self._save_id_free_review_history(old_path)
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        moved, new_path = self._move_combined_fixture(torrent, old_path)
        row = self._migration_episode(new_path, "Show", position=731, count=2)
        self.assertEqual(self._import_migration_rows({"episodes": [row]}), [])
        destination_key = self.catalog.find_path(new_path)
        self.assertIsNotNone(destination_key)
        self.assertNotEqual(destination_key, key)
        controller, writes = self._controller({})
        self.addCleanup(controller.close)
        delegate = controller.rpc
        playing = True
        samples = []

        def rpc(method: str, arguments: dict[str, Any]) -> Any:
            if method == "Player.GetActivePlayers":
                return [{"type": "video", "playerid": 1}] if playing else []
            if method == "Player.GetItem":
                return {"item": {"file": str(new_path)}}
            if method == "Player.GetProperties":
                return {"time": {}, "totaltime": {}, "speed": 1}
            if method == "Files.GetFileDetails":
                samples.append(arguments["file"])
                return {
                    "filedetails": {
                        "file": str(new_path),
                        "playcount": 3,
                        "lastplayed": "2026-01-03 12:00:00",
                        "resume": {"position": 812, "total": 2400},
                    }
                }
            return delegate(method, arguments)

        controller.rpc = rpc
        controller.capture()
        self.assertEqual(controller.active["key"], destination_key)
        self.assertEqual(self.catalog.ingest([moved], now=103)["errors"], [])
        self.assertEqual(
            self.media._identity.canonical_key(
                self.catalog.state["items"], destination_key
            ),
            key,
        )
        self.assertNotIn(destination_key, self.catalog.state["items"])
        self._reload()
        self.assertEqual(
            self.media._identity.canonical_key(
                self.catalog.state["items"], destination_key
            ),
            key,
        )
        # Keep the real captured session while reopening its durable catalogue.
        controller.catalog = self.catalog
        playing = False
        controller.capture()
        self.assertIsNone(controller.active)
        self.assertEqual(samples, [str(new_path)])
        self.assertEqual(writes, [])
        self._assert_migration_progress(key, 812, 3)
        self._reload()
        self._assert_migration_progress(key, 812, 3)

    def test_known_native_show_survives_reindex_without_show_metadata(
        self,
    ) -> None:
        path = self.download / "Capture.S01E01-E02.mkv"
        path.write_bytes(b"fixture-video")
        original = self._migration_episode(path, "Original Show", position=731, count=2)
        self.assertEqual(
            self._import_migration_rows(
                self._migration_show_rows(original, "42", "Original Show")
            ),
            [],
        )
        key = self.catalog.find_path(path)
        self._reload()
        # A new native row models reindexing, not an observed user bookmark clear.
        missing = self._migration_episode(path, "", native_id=3)
        missing.pop("showtitle")
        writes = self._import_migration_rows({"episodes": [missing], "tvshows": []})
        self.assertEqual(self.catalog.find_path(path), key)
        self.assertEqual(len(self.catalog.state["items"]), 1)
        self.assertEqual(
            self.media._identity.show_ids(self.catalog.state["items"][key]),
            {"tvdb": "42"},
        )
        self._assert_migration_progress(key, 731, 2)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][0], "VideoLibrary.SetEpisodeDetails")
        self.assertEqual(writes[0][1]["episodeid"], 3)
        self.assertEqual(writes[0][1]["playcount"], 2)
        self.assertEqual(writes[0][1]["resume"], {"position": 731, "total": 2400})
        self._reload()
        self.assertEqual(self.catalog.find_path(path), key)
        self._assert_migration_progress(key, 731, 2)

    def test_split_alias_retains_history_after_daemon_restart(self) -> None:
        case = self._seed_owned_mixed_native_assets()
        self.assertEqual(self._import_migration_rows({"episodes": case["rows"]}), [])
        key = self._assert_native_split_asset(case)
        restarted = copy.deepcopy(case["combined"])
        restarted.update(
            id=17,
            _daemon_epoch="00000000-0000-4000-8000-000000000002:789:123",
        )
        incoming = self.media._torrent_module.asset_instance(restarted)
        self.assertFalse(
            self.media._torrent_module.new_asset_instance(
                case["asset"]["torrent_instance"], incoming
            )
        )
        self.assertEqual(
            self.catalog.ingest([restarted, case["single"]], now=103)["errors"], []
        )
        self.assertEqual(self.rows(restarted)[0]["content_key"], key)
        asset = self.catalog.state["items"][key]["assets"][case["asset_key"]]
        self.assertEqual(asset["torrent_instance"], incoming)
        self.assertIn(
            {
                **case["asset"]["torrent_instance"],
                "source_path": case["asset"]["source_path"],
            },
            asset["retired_instances"],
        )
        self._reload()
        alias = Path(case["asset"]["library_path"])
        row = self._provider_episode_row(alias, numbered=True, position=731, count=2)
        row["episodeid"] = 2
        writes = self._import_migration_rows({"episodes": [case["rows"][0], row]})
        self.assertEqual(writes, [], "Restart must not restore mixed 900/count3")
        self.assertEqual(self.catalog.native_path_owner(alias), (key, False))
        self._assert_migration_progress(key, 731, 2)
        self._assert_migration_progress(case["mixed_key"], 900, 3)
        self._reload()
        self.assertEqual(self.catalog.native_path_owner(alias), (key, False))
        self._assert_migration_progress(key, 731, 2)

    def test_legacy_episode_ids_stay_cleared_after_relocation_merge(self) -> None:
        name = "Show.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Show", [name])
        self._migration_instance(torrent, 7)
        old_path = self.download / name
        key = self._save_id_free_review_history(old_path)
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        enriched = self._provider_episode_row(
            old_path, numbered=False, position=731, count=2
        )
        with patch.object(
            self.catalog,
            "resolve_path_metadata",
            side_effect=self._predecessor_path_metadata,
        ):
            self.assertEqual(
                self._import_migration_rows({"episodes": [enriched]}, restore=False),
                [],
            )
        self.assertEqual(
            self.media._identity.content_ids(self.catalog.state["items"][key]),
            {"tvdb": "10"},
        )
        self._reload()
        moved, new_path = self._move_combined_fixture(torrent, old_path)
        destination = self._migration_episode(
            new_path, "Show", native_id=3, position=731, count=2
        )
        self.assertEqual(self._import_migration_rows({"episodes": [destination]}), [])
        self.assertNotEqual(self.catalog.find_path(new_path), key)
        self.assertEqual(self.catalog.ingest([moved], now=103)["errors"], [])
        self.assertEqual(self.rows(moved)[0]["content_key"], key)
        self.assertEqual(
            self.media._identity.content_ids(self.catalog.state["items"][key]), {}
        )
        single = self.torrent("b" * 40, "Show", ["Show.S01E01.mkv"])
        self._migration_instance(single, 8)
        single_path = self.download / "Show.S01E01.mkv"
        single_path.with_suffix(".nfo").write_text(
            "<episodedetails><title>Pilot</title><season>1</season><episode>1</episode>"
            '<uniqueid type="tvdb">10</uniqueid></episodedetails>'
        )
        self.assertEqual(self.catalog.ingest([moved, single], now=104)["errors"], [])
        single_key = self.rows(single)[0]["content_key"]
        self.assertNotEqual(single_key, key)
        single_row = self._provider_episode_row(
            single_path, numbered=True, position=900, count=3
        )
        self.assertEqual(
            self._import_migration_rows({"episodes": [destination, single_row]}), []
        )
        self._assert_migration_progress(key, 731, 2)
        self._assert_migration_progress(single_key, 900, 3)
        self._reload()
        self.assertEqual(self.catalog.find_path(new_path), key)
        self.assertEqual(self.catalog.find_path(single_path), single_key)
        self.assertEqual(
            self.media._identity.content_ids(self.catalog.state["items"][key]), {}
        )
        self._assert_migration_progress(key, 731, 2)

    def test_same_torrent_restart_preserves_native_show_over_filename(self) -> None:
        name = "Capture.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Capture", [name])
        self._migration_instance(torrent, 7)
        path = self.download / name
        row = self._migration_episode(
            path, "Native Canonical Show", position=731, count=2
        )
        self.assertEqual(self._import_migration_rows({"episodes": [row]}), [])
        key = self.catalog.find_path(path)
        for now in (102, 103):
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            self.assertEqual(self.rows(torrent)[0]["content_key"], key)
            self._assert_migration_progress(key, 731, 2)
            self._reload()
        restarted = copy.deepcopy(torrent)
        restarted.update(
            id=17,
            _daemon_epoch="00000000-0000-4000-8000-000000000002:789:123",
        )
        self.assertFalse(
            self.media._torrent_module.new_asset_instance(
                self.media._torrent_module.asset_instance(torrent),
                self.media._torrent_module.asset_instance(restarted),
            )
        )
        for now in (104, 105):
            self.assertEqual(self.catalog.ingest([restarted], now=now)["errors"], [])
            item = self.rows(restarted)[0]
            self.assertEqual(item["content_key"], key)
            self.assertEqual(item["show_title"], "Native Canonical Show")
            self._assert_migration_progress(key, 731, 2)
            self._reload()

    def test_split_relocation_deleted_alias_keeps_native_and_file_history(
        self,
    ) -> None:
        case = self._seed_owned_mixed_native_assets()
        self.assertEqual(self._import_migration_rows({"episodes": case["rows"]}), [])
        key = self._assert_native_split_asset(case)
        old_path = self.download / "Show.S01E01-E02.mkv"
        alias = Path(case["asset"]["library_path"])
        self.assertTrue(alias.is_symlink())
        moved, new_path = self._move_combined_fixture(case["combined"], old_path)
        self.assertTrue(
            self.media._torrent_module.verified_asset_relocation(
                case["asset"], moved, new_path
            )
        )
        self.assertEqual(
            self.catalog.ingest([moved, case["single"]], now=103)["errors"], []
        )
        self.assertEqual(self.rows(moved)[0]["content_key"], key)
        alias.unlink(missing_ok=True)
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())
        self._reload()
        row = self._provider_episode_row(alias, numbered=True, position=731, count=2)
        row["episodeid"] = 2
        writes = self._import_migration_rows({"episodes": [case["rows"][0], row]})
        self.assertEqual(writes, [], "Deleted alias must not restore mixed 900/count3")
        self.assertEqual(self.catalog.native_path_owner(alias), (key, False))
        self._assert_migration_progress(key, 731, 2)
        self._assert_migration_progress(case["mixed_key"], 900, 3)
        controller, writes = self._controller({})
        try:
            controller.import_file_history(
                [
                    {
                        "file": str(alias),
                        "playcount": 2,
                        "lastplayed": "2026-01-03 12:00:00",
                        "resume": {"position": 813, "total": 2400},
                    }
                ]
            )
        finally:
            controller.close()
        self.assertEqual(writes, [])
        self._assert_migration_progress(key, 813, 2)
        self._assert_migration_progress(case["mixed_key"], 900, 3)
        self._reload()
        self.assertEqual(self.catalog.find_path(new_path), key)
        self._assert_migration_progress(key, 813, 2)
        self._assert_migration_progress(case["mixed_key"], 900, 3)

    def test_predecessor_destination_show_ids_survive_relocation_merge(
        self,
    ) -> None:
        name = "Show.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Show", [name])
        self._migration_instance(torrent, 7)
        old_path = self.download / name
        key = self._save_id_free_review_history(old_path)
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        moved, new_path = self._move_combined_fixture(torrent, old_path)
        destination = self._migration_episode(
            new_path, "Show", native_id=3, position=731, count=2
        )
        # V16 returned after transfer; its seed did not reconcile show groups.
        with patch.object(
            self.media._identity,
            "reconcile_combined_path",
            side_effect=lambda metadata, _state, _context: metadata,
        ):
            self.assertEqual(
                self._import_migration_rows(
                    self._migration_show_rows(destination, "42", "Show")
                ),
                [],
            )
        destination_key = self.catalog.find_path(new_path)
        self.assertIsNotNone(destination_key)
        self.assertNotEqual(destination_key, key)
        original = self.catalog.state["items"][key]
        destination_item = self.catalog.state["items"][destination_key]
        self.assertIn(
            str(old_path), {row["source_path"] for row in original["assets"].values()}
        )
        self.assertEqual(
            {row["source_path"] for row in destination_item["assets"].values()},
            {str(new_path)},
        )
        self.assertNotIn(destination_key, original.get("content_aliases", []))
        self._assert_migration_progress(key, 731, 2)
        self._assert_migration_progress(destination_key, 731, 2)
        self.assertEqual(
            self.media._identity.show_ids(self.catalog.state["items"][key]), {}
        )
        self.assertEqual(
            self.media._identity.show_ids(self.catalog.state["items"][destination_key]),
            {"tvdb": "42"},
        )
        self.catalog.save()
        self._reload()
        self.assertEqual(self.catalog.ingest([moved], now=103)["errors"], [])
        self.assertEqual(self.rows(moved)[0]["content_key"], key)
        self.assertNotIn(destination_key, self.catalog.state["items"])
        self.assertEqual(
            self.media._identity.show_ids(self.catalog.state["items"][key]),
            {"tvdb": "42"},
        )
        self._assert_migration_progress(key, 731, 2)
        self._reload()
        self.assertEqual(
            self.media._identity.show_ids(self.catalog.state["items"][key]),
            {"tvdb": "42"},
        )
        self._assert_migration_progress(key, 731, 2)

    def _seed_owned_combined_show_correction(self) -> dict[str, Any]:
        name = "Capture.S01E01-E02.mkv"
        torrent = self.torrent("a" * 40, "Capture", [name])
        self._migration_instance(torrent, 7)
        path = self.download / name
        old_key = self._save_id_free_review_history(path)
        self._write_review_show_nfo(path, "Show A", {"tvdb": "101"})
        path.with_suffix(".nfo").write_text(
            f"<episodedetails><title>{path.stem}</title>"
            "<season>1</season><episode>1</episode>"
            '<uniqueid type="tvdb">10</uniqueid></episodedetails>'
        )

        def legacy_metadata(path, _relative, torrent, _source) -> dict[str, Any]:
            return {
                "ambiguous": False,
                **self.catalog._episode_metadata(
                    path,
                    torrent,
                    "Show A",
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
            ),
        ):
            self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        self.assertEqual(self.rows(torrent)[0]["content_key"], old_key)
        asset_key = "a" * 40 + ":0"
        asset = self.catalog.state["items"][old_key]["assets"][asset_key]
        alias = Path(asset["library_path"])
        owned = copy.deepcopy(asset["owned_link"])
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.resolve(), path)
        original = self._migration_episode(path, "Show A", position=731, count=2)
        self.assertEqual(
            self._import_migration_rows(
                self._migration_show_rows(original, "101", "Show A")
            ),
            [],
        )
        self.assertEqual(self.catalog.find_path(path), old_key)
        self.assertTrue(self.catalog.state["items"][old_key]["ambiguous"])
        self.assertEqual(
            self.media._identity.content_ids(self.catalog.state["items"][old_key]),
            {},
        )
        corrected = self._migration_episode(
            path, "Show B", native_id=3, position=731, count=2
        )
        self.assertEqual(
            self._import_migration_rows(
                self._migration_show_rows(corrected, "202", "Show B")
            ),
            [],
        )
        current_key = self.catalog.find_path(path)
        self.assertNotEqual(current_key, old_key)
        current = self.catalog.state["items"][current_key]["assets"][asset_key]
        self.assertEqual(current["library_path"], str(alias))
        self.assertEqual(current["owned_link"], owned)
        self.assertTrue(current["available"])
        self.catalog.save()
        self._reload()
        return {
            "old_key": old_key,
            "current_key": current_key,
            "asset_key": asset_key,
            "source": path,
            "alias": alias,
            "owned": owned,
            "original_row": original,
        }

    def test_corrected_combined_alias_accepts_current_show_without_orphan(
        self,
    ) -> None:
        case = self._seed_owned_combined_show_correction()
        old_key, current_key = case["old_key"], case["current_key"]
        self.assertEqual(self.catalog.native_path_owner(case["alias"]), (old_key, True))
        acknowledged = self._provider_episode_row(
            case["alias"], numbered=True, position=123, count=2
        )
        acknowledged.update(
            episodeid=3,
            title=case["source"].stem,
            showtitle="Show B",
            lastplayed="2026-01-03 12:00:00",
        )
        self.assertEqual(
            self._import_migration_rows(
                self._migration_show_rows(acknowledged, "202", "Show B")
            ),
            [],
        )
        self.assertEqual(set(self.catalog.state["items"]), {old_key, current_key})
        self.assertEqual(self.catalog.find_path(case["source"]), current_key)
        self._assert_migration_progress(current_key, 123, 2)
        self._assert_migration_progress(old_key, 731, 2)
        self.assertEqual(self.catalog.native_path_owner(case["alias"]), (old_key, True))
        stale = {**case["original_row"], "file": str(case["alias"])}
        self.assertEqual(
            self._import_migration_rows(
                self._migration_show_rows(stale, "101", "Show A")
            ),
            [],
        )
        self.assertEqual(set(self.catalog.state["items"]), {old_key, current_key})
        self._assert_migration_progress(current_key, 123, 2)
        self._assert_migration_progress(old_key, 731, 2)
        current = self.catalog.state["items"][current_key]["assets"][case["asset_key"]]
        self.assertEqual(current["library_path"], str(case["alias"]))
        self.assertEqual(current["owned_link"], case["owned"])
        self.assertTrue(current["available"])
        self.assertFalse(current.get("superseded_by"))
        self.assertFalse(current.get("superseded_asset_id"))
        self._reload()
        self.assertEqual(self.catalog.find_path(case["source"]), current_key)
        self._assert_migration_progress(current_key, 123, 2)
        self._assert_migration_progress(old_key, 731, 2)

    def test_recorded_combined_alias_survives_generic_unregistered_torrent(
        self,
    ) -> None:
        self._assert_observed_combined_alias_keeps_native_history(reverse=False)
        source = self.download / "capture.mkv"
        single = self.download / "Show.S01E01.mkv"
        key = self.catalog.find_path(source)
        single_key = self.catalog.find_path(single)
        size = source.stat().st_size
        torrent = {
            "hashString": "a" * 40,
            "name": "capture.mkv",
            "downloadDir": str(self.download),
            "files": [{"name": "capture.mkv", "length": size, "bytesCompleted": size}],
            "fileStats": [{"wanted": True, "bytesCompleted": size}],
            "status": 6,
            "doneDate": 100,
        }
        self._migration_instance(torrent, 7)
        self.assertNotIn(torrent["hashString"], self.catalog.state["sources"])
        self.assertNotIn("media_type", torrent)
        for now in (103, 104):
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            item = self.rows(torrent)[0]
            self.assertEqual(item["content_key"], key)
            self.assertEqual(item["media_type"], "series")
            self.assertTrue(item["ambiguous"])
            self.assertEqual(item["show_title"], "Show")
            self.assertEqual(self.media._identity.content_ids(item), {})
            self._assert_migration_progress(key, 731, 2)
            self._assert_migration_progress(single_key, 900, 3)
            self.assertEqual(
                self.catalog.select_manual_file(source)["content_key"], key
            )
            self._reload()
        self.assertEqual(self.catalog.find_path(source), key)
        self._assert_migration_progress(key, 731, 2)

    def test_file_only_combined_alias_keeps_untyped_torrent_fallback(self) -> None:
        source = self.download / "capture.mkv"
        source.write_bytes(b"fixture-video")
        alias = self.root / "native-library" / "Show.S01E01-E02.mkv"
        alias.parent.mkdir()
        alias.symlink_to(source)
        key = self._save_id_free_review_history(alias)
        saved = self.catalog.state["items"][key]
        self.assertEqual(saved["media_type"], "movies")
        self.assertEqual(saved["identity_basis"], "native_file")
        size = source.stat().st_size
        torrent = {
            "hashString": "a" * 40,
            "name": "capture.mkv",
            "downloadDir": str(self.download),
            "files": [{"name": "capture.mkv", "length": size, "bytesCompleted": size}],
            "fileStats": [{"wanted": True, "bytesCompleted": size}],
            "status": 6,
            "doneDate": 100,
        }
        self._migration_instance(torrent, 7)
        self.assertNotIn(torrent["hashString"], self.catalog.state["sources"])
        self.assertFalse(source.with_suffix(".nfo").exists())
        for now in (102, 103):
            self._reload()
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            item = self.rows(torrent)[0]
            self.assertEqual(item["content_key"], key)
            self.assertEqual(item["media_type"], "movies")
            self.assertEqual(self.media._identity.content_ids(item), {})
            self.assertEqual(self.media._identity.show_ids(item), {})
            self._assert_migration_progress(key, 731, 2)
            selected = self.catalog.select_manual_file(source)
            self.assertEqual(selected["content_key"], key)
            self.assertEqual(selected["torrent_hash"], torrent["hashString"])
            self.assertEqual(
                self.catalog.state["torrents"][torrent["hashString"]]["file_keys"],
                {"0": key},
            )
        self._reload()
        self.assertEqual(self.catalog.find_path(source), key)
        self.assertEqual(len(self.catalog.state["items"]), 1)
        self._assert_migration_progress(key, 731, 2)

    def test_replacement_torrent_cannot_reuse_retired_combined_label(self) -> None:
        name = "Show.S01E01.mkv"
        first = self.torrent("a" * 40, "Show", [name])
        self._migration_instance(first, 7)
        source = self.download / name
        alias = self.root / "native-library" / "Show.S01E01-E02.mkv"
        alias.parent.mkdir()
        alias.symlink_to(source)
        row = self._migration_episode(alias, "Show", position=731, count=2)
        self.assertEqual(self._import_migration_rows({"episodes": [row]}), [])
        self.assertEqual(self.catalog.ingest([first], now=102)["errors"], [])
        self.assertTrue(self.rows(first)[0]["ambiguous"])
        second = self.torrent("b" * 40, "Show", [name])
        self._migration_instance(second, 8)
        second["addedDate"] = 20
        self.assertEqual(self.catalog.ingest([second], now=103)["errors"], [])
        current = self.rows(second)[0]
        key, progress = current["content_key"], copy.deepcopy(current["progress"])
        self.assertFalse(current["ambiguous"])
        self.assertEqual((current["season"], current["episode"]), (1, 1))
        self.assertTrue(
            any(
                asset.get("legacy")
                and asset.get("library_path") == str(alias)
                and asset.get("superseded_asset_id") == second["hashString"] + ":0"
                for item in self.catalog.state["items"].values()
                for asset in item["assets"].values()
            )
        )
        for now in (104, 105):
            self._reload()
            self.assertEqual(self.catalog.ingest([second], now=now)["errors"], [])
            current = self.rows(second)[0]
            self.assertEqual(current["content_key"], key)
            self.assertFalse(current["ambiguous"])
            self.assertEqual((current["season"], current["episode"]), (1, 1))
            self.assertEqual(current["progress"], progress)
            selected = self.catalog.select(
                "series", torrent_hash=second["hashString"], root=source
            )
            self.assertEqual(selected["content_key"], key)
            self.assertEqual(selected["torrent_hash"], second["hashString"])


if __name__ == "__main__":
    unittest.main()
