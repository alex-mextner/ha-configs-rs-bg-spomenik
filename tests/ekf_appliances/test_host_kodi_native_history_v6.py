"""Preserve native history ownership across ambiguous metadata and replaced files."""

# Keep the repository's nonpackage unittest harness and concrete assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import importlib.util
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

JsonObject = dict[str, Any]


def _fixture(name: str) -> Any:
    """Load sibling fixtures under unittest and pytest's importlib collection."""
    spec = importlib.util.spec_from_file_location(
        "native_v6_" + name, Path(__file__).with_name(name + ".py")
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


history_fixture = _fixture("test_host_kodi_media_history")
identity_fixture = _fixture("test_host_kodi_media_identity")


class NativeHistoryBoundaryTests(unittest.TestCase):
    """Exercise the production import paths with temporary catalogues and RPC rows."""

    @classmethod
    def setUpClass(cls) -> None:
        identity_fixture.MediaIdentityTests.setUpClass()
        history_fixture.NativeFileHistoryTests.setUpClass()

    def setUp(self) -> None:
        self.env = identity_fixture.MediaIdentityTests(methodName="runTest")
        self.env.setUp()
        self.addCleanup(self.env.doCleanups)

    @staticmethod
    def torrent(path: Any, digest: str, title: str, identifier: int) -> JsonObject:
        size = path.stat().st_size
        return {
            "id": identifier,
            "hashString": digest,
            "name": title,
            "downloadDir": str(path.parent),
            "addedDate": identifier,
            "status": 6,
            "files": [{"name": path.name, "length": size, "bytesCompleted": size}],
            "fileStats": [{"wanted": True, "bytesCompleted": size}],
        }

    def replacement_pair(self, *, owner_retained: bool = True) -> tuple[str, str, str]:
        """Build replaced media with either an owned or owner-retained old alias."""
        catalog = self.env.catalog
        path = self.env.base / "downloads/shared.mkv"
        path.parent.mkdir()
        path.write_bytes(b"original completed movie")
        original = self.torrent(path, "a" * 40, "Original.2000", 7)
        catalog.register_source({"hash": "a" * 40, "media_type": "movies"})
        catalog.ingest([original], now=100)
        old_key = catalog.state["torrents"]["a" * 40]["file_keys"]["0"]
        old_asset = next(iter(catalog.state["items"][old_key]["assets"].values()))
        alias = old_asset["library_path"]
        if owner_retained:
            replacement_alias = Path(alias).with_suffix(".owner")
            replacement_alias.symlink_to(path)
            replacement_alias.replace(alias)
            self.assertNotEqual(
                Path(alias).lstat().st_ino, old_asset["owned_link"]["inode"]
            )
        catalog.update_progress(
            old_key,
            {"position": 731, "total": 2400, "playcount": 1, "lastplayed": 1700000000},
        )
        path.write_bytes(b"replacement completed movie")
        replacement = self.torrent(path, "b" * 40, "Replacement.2020", 8)
        catalog.register_source({"hash": "b" * 40, "media_type": "movies"})
        catalog.ingest([original, replacement], now=200)
        new_key = catalog.state["torrents"]["b" * 40]["file_keys"]["0"]
        self.assertNotEqual(old_key, new_key)
        self.assertEqual(catalog.native_path_owner(alias), (old_key, True))
        if owner_retained:
            self.assertTrue(Path(alias).is_symlink())
            self.assertEqual(Path(alias).resolve(), path.resolve())
            self.assertEqual(catalog.find_path(alias), new_key)
        else:
            self.assertFalse(Path(alias).is_symlink())
            self.assertIsNone(catalog.find_path(alias))
        return old_key, new_key, alias

    def test_owned_retired_alias_is_removed_without_losing_saved_history(self) -> None:
        """Retire a verified generated alias while preserving both identities."""
        old_key, new_key, alias = self.replacement_pair(owner_retained=False)
        self.assertFalse(Path(alias).exists())
        self.assertIsNone(self.env.catalog.find_path(alias))
        self.assertEqual(
            self.env.catalog.state["items"][old_key]["progress"]["position"], 731
        )
        self.assertEqual(
            self.env.catalog.state["items"][new_key]["progress"].get("position", 0), 0
        )

    def test_restore_uses_the_resolved_identity_after_retired_alias_correction(
        self,
    ) -> None:
        old_key, new_key, alias = self.replacement_pair()
        native = self.env.movie(
            alias,
            title="Replacement",
            year=2020,
            playcount=0,
            lastplayed="",
            resume={"position": 0, "total": 2400},
        )
        controller, writes = self.env.controller({"movies": [native]})
        result = controller.import_library(restore=True)
        self.assertEqual(result["restored"], 0)
        self.assertEqual(writes, [])
        self.assertEqual(
            self.env.catalog.state["items"][old_key]["progress"]["position"], 731
        )
        self.assertEqual(
            self.env.catalog.state["items"][new_key]["progress"]["playcount"], 0
        )
        self.assertEqual(
            self.env.catalog.state["items"][new_key]["progress"]["position"], 0
        )

    def test_raw_retired_alias_history_cannot_borrow_replacement_metadata(self) -> None:
        old_key, new_key, alias = self.replacement_pair()
        expected_title = self.env.catalog.state["items"][new_key]["title"]
        controller, writes = self.env.controller({})
        result = controller.import_file_history(
            [
                {
                    "file": alias,
                    "playcount": 1,
                    "lastplayed": "2026-01-01 12:00:00",
                    "resume": {"position": 731, "total": 2400},
                }
            ]
        )
        self.assertEqual(result["files"], 1)
        self.assertEqual(writes, [])
        self.assertEqual(
            self.env.catalog.state["items"][old_key]["progress"]["position"], 731
        )
        replacement = self.env.catalog.state["items"][new_key]
        self.assertEqual(replacement["progress"].get("playcount", 0), 0)
        self.assertEqual(replacement["progress"].get("position", 0), 0)
        self.assertEqual(replacement["title"], expected_title)

    def test_unnumbered_native_files_remain_separate_until_numbering_is_known(
        self,
    ) -> None:
        for season, show_ids in ((-1, {}), (1, {"tvdb": "42"})):
            with self.subTest(season=season, show_ids=show_ids):
                self.env.new_catalog()
                rows = {
                    "tvshows": [{"tvshowid": 3, "title": "Show", "uniqueid": show_ids}],
                    "episodes": [
                        {
                            "episodeid": number,
                            "file": f"/missing/{title}.mkv",
                            "title": title,
                            "showtitle": "Show",
                            "tvshowid": 3,
                            "season": season,
                            "episode": -1,
                            "uniqueid": {},
                            "playcount": count,
                            "lastplayed": "",
                            "resume": {"position": position, "total": 1200},
                        }
                        for number, title, count, position in (
                            (1, "Pilot", 1, 731),
                            (2, "Finale", 0, 0),
                        )
                    ],
                }
                controller, writes = self.env.controller(rows)
                controller.import_library(restore=True)
                catalog = self.env.catalog
                pilot = catalog.find_path("/missing/Pilot.mkv")
                finale = catalog.find_path("/missing/Finale.mkv")
                self.assertNotEqual(pilot, finale)
                self.assertEqual(len(catalog.state["items"]), 2)
                self.assertEqual(
                    catalog.state["items"][pilot]["progress"]["position"], 731
                )
                self.assertEqual(
                    catalog.state["items"][finale]["progress"]["playcount"], 0
                )
                controller.import_library(restore=True)
                self.assertEqual(catalog.find_path("/missing/Pilot.mkv"), pilot)
                self.assertEqual(len(catalog.state["items"]), 2)
                rows["episodes"][0].update(season=1, episode=1)
                controller.import_library(restore=True)
                self.assertEqual(catalog.find_path("/missing/Pilot.mkv"), pilot)
                self.assertEqual(catalog.state["items"][pilot]["episode"], 1)
                self.assertFalse(catalog.state["items"][pilot]["ambiguous"])
                self.assertEqual(
                    catalog.state["items"][pilot]["progress"]["position"], 731
                )
                self.assertEqual(
                    catalog.state["items"][finale]["progress"]["playcount"], 0
                )
                self.assertEqual(len(catalog.state["items"]), 2)
                self.assertEqual(writes, [])

    def test_repeated_direct_import_observes_reset_on_a_nonlegacy_asset(self) -> None:
        env = history_fixture.NativeFileHistoryTests(methodName="runTest")
        env.setUp()
        self.addCleanup(env.doCleanups)
        env.movie.parent.mkdir()
        env.movie.write_bytes(b"completed torrent movie")
        torrent = self.torrent(env.movie, "c" * 40, "Old.Movie.2001", 9)
        env.catalog.ingest([torrent], now=100)
        key = env.catalog.find_path(str(env.movie))
        self.assertTrue(env.catalog.state["items"][key]["assets"])
        self.assertTrue(
            all(
                not asset.get("legacy")
                for asset in env.catalog.state["items"][key]["assets"].values()
            )
        )
        with closing(sqlite3.connect(env.database)) as connection, connection:
            connection.execute("INSERT INTO bookmark VALUES(1,1,1,731,2400)")
        with patch.object(
            env.controller, "rpc", side_effect=OSError("offline fixture")
        ):
            first = env.import_history()
            self.assertEqual(first["files"], 1)
            self.assertEqual(
                env.catalog.state["items"][key]["progress"]["position"], 731
            )
            with closing(sqlite3.connect(env.database)) as connection, connection:
                connection.execute(
                    "UPDATE files SET playCount=0,lastPlayed=NULL WHERE idFile=1"
                )
                connection.execute("DELETE FROM bookmark WHERE idFile=1")
            result = env.import_history()
        self.assertEqual(result["files"], 1)
        self.assertEqual(result["rpc_unavailable"], 1)
        self.assertEqual(env.catalog.state["items"][key]["progress"]["position"], 0)
        self.assertEqual(env.catalog.state["items"][key]["progress"]["playcount"], 0)


if __name__ == "__main__":
    unittest.main()
