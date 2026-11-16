"""Preserve task-owned links and historical identities across media corrections."""

# Preserve nonpackage discovery and real unittest assertions.
# ruff: noqa: PT009, PT027, INP001
from __future__ import annotations

import copy
import importlib.util
import runpy
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
FIRST = "a" * 40
SECOND = "b" * 40
EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"


migration_fixture = types.SimpleNamespace(
    **runpy.run_path(
        str(Path(__file__).with_name("test_host_native_migration_compatibility.py"))
    )
)


class AssetOwnershipTests(unittest.TestCase):
    """Owner edits and retired snapshots cannot seize a current media asset."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "asset_ownership_media", ROOT / "scripts/host/ha_kodi_media.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture_module_unavailable"
            raise ImportError(message)
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-asset-ownership-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.catalog = self.media.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "archive",
            minimum_size=1,
        )
        self.first = self.torrent(FIRST, 7, provider=10)
        self.catalog.ingest([self.first], now=200)
        self.original_key = self.key(FIRST)
        self.original_link = self.asset(FIRST)["library_path"]
        self.original_fingerprint = copy.deepcopy(self.asset(FIRST)["owned_link"])
        self.native_rows = [self.native_row(provider=10, watched=1, position=731)]
        self.controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                self.native_rpc,
                None,
                list,
                lambda: True,
                lambda *_args, **_kwargs: None,
            ),
        )
        self.controller.import_library()

    def write_nfo(self, path: Path, provider: int) -> None:
        path.with_suffix(".nfo").write_text(
            "<movie><title>Shared Movie</title><year>2020</year>"
            f'<uniqueid type="tmdb" default="true">{provider}</uniqueid></movie>'
        )

    def torrent(
        self, digest: str, native_id: int, *, provider: int, complete: bool = True
    ) -> dict[str, Any]:
        path = self.download / "Shared.Movie.2020.mkv"
        path.write_bytes(b"fixture video data" * 8)
        self.write_nfo(path, provider)
        size = path.stat().st_size
        completed = size if complete else 0
        self.catalog.register_source({"hash": digest, "media_type": "movies"})
        return {
            "id": native_id,
            "hashString": digest,
            "_daemon_epoch": EPOCH,
            "_rpc_session": "fixture-session",
            "addedDate": 100 + native_id,
            "name": path.name,
            "downloadDir": str(self.download),
            "doneDate": 150 + native_id if complete else 0,
            "files": [{"name": path.name, "length": size, "bytesCompleted": completed}],
            "fileStats": [{"wanted": True, "bytesCompleted": completed}],
            "status": 6 if complete else 4,
        }

    def key(self, digest: str) -> str:
        return self.catalog.state["torrents"][digest]["file_keys"]["0"]

    def asset(self, digest: str) -> dict[str, Any]:
        return self.catalog.state["items"][self.key(digest)]["assets"][digest + ":0"]

    def native_row(
        self, *, provider: int, watched: int, position: float
    ) -> dict[str, Any]:
        return {
            "movieid": 1,
            "file": self.original_link,
            "title": "Shared Movie",
            "year": 2020,
            "uniqueid": {"tmdb": str(provider)},
            "playcount": watched,
            "lastplayed": "",
            "resume": {"position": position, "total": 1800},
        }

    def native_rpc(self, method: str, _params: dict[str, Any]) -> dict[str, Any]:
        collections = {
            "VideoLibrary.GetTVShows": ("tvshows", []),
            "VideoLibrary.GetMovies": ("movies", self.native_rows),
            "VideoLibrary.GetEpisodes": ("episodes", []),
        }
        if method not in collections:
            return self.fail(f"Unexpected native mutation: {method}")
        name, rows = collections[method]
        return {name: copy.deepcopy(rows), "limits": {"total": len(rows)}}

    def correct_provider(self) -> str:
        self.write_nfo(self.download / self.first["files"][0]["name"], 20)
        self.catalog.ingest([self.first], now=201)
        corrected = self.key(FIRST)
        self.assertNotEqual(corrected, self.original_key)
        return corrected

    def move_download(self, torrent: dict[str, Any], *, provider: int) -> Path:
        destination = self.root / f"relocated-{torrent['id']}"
        destination.mkdir()
        name = torrent["files"][0]["name"]
        old = Path(torrent["downloadDir"]) / name
        moved = destination / name
        old.rename(moved)
        old.with_suffix(".nfo").rename(moved.with_suffix(".nfo"))
        self.write_nfo(moved, provider)
        torrent["downloadDir"] = str(destination)
        return moved

    def replacement(self) -> dict[str, Any]:
        second = self.torrent(SECOND, 8, provider=20, complete=False)
        self.catalog.ingest([second], now=202)
        self.assertFalse(self.asset(FIRST)["available"])
        return second

    def relocated_verified_copy(self, *, complete: bool = True) -> tuple[dict, Path]:
        moved = copy.deepcopy(self.first)
        directory = self.root / "verified-copy"
        directory.mkdir()
        path = directory / moved["files"][0]["name"]
        path.write_bytes(b"a" * moved["files"][0]["length"])
        self.write_nfo(path, 10)
        moved["downloadDir"] = str(directory)
        if not complete:
            moved["files"][0]["bytesCompleted"] = 0
            moved["fileStats"][0]["bytesCompleted"] = 0
            moved["status"] = 4
        return moved, path

    def test_provider_correction_preserves_owned_link_through_move(self) -> None:
        corrected = self.correct_provider()
        transferred = copy.deepcopy(self.asset(FIRST).get("owned_link"))
        moved = self.move_download(self.first, provider=20)
        result = self.catalog.ingest([self.first], now=203)
        self.assertEqual(result["errors"], [])
        selected = self.catalog.select_exact(corrected, FIRST, FIRST + ":0")
        self.assertEqual(Path(selected["library_path"]).resolve(), moved)
        self.assertEqual(transferred, self.original_fingerprint)
        self.assertEqual(
            self.catalog.state["items"][self.original_key]["progress"]["position"], 731
        )

    def test_stale_native_then_acknowledgement_keeps_corrected_asset(self) -> None:
        corrected = self.correct_provider()
        self.assertEqual(self.asset(FIRST)["library_path"], self.original_link)
        self.controller.import_library()
        self.catalog.ingest([self.first], now=203)
        selected = self.catalog.select_exact(corrected, FIRST, FIRST + ":0")
        self.assertEqual(selected["provider_ids"], {"tmdb": "20"})
        self.assertEqual(
            self.catalog.native_path_owner(self.original_link),
            (self.original_key, True),
        )
        self.native_rows = [self.native_row(provider=20, watched=0, position=0)]
        self.controller.import_library()
        self.catalog.ingest([self.first], now=204)
        self.catalog.ingest([self.first], now=205)
        selected = self.catalog.select_exact(corrected, FIRST, FIRST + ":0")
        self.assertEqual(selected["resume"]["position"], 0)
        self.assertEqual(
            set(self.catalog.state["items"]), {self.original_key, corrected}
        )
        active = [
            asset
            for item in self.catalog.state["items"].values()
            for asset in item["assets"].values()
            if asset.get("available")
        ]
        self.assertEqual(len(active), 1)
        self.assertEqual(
            self.catalog.state["items"][self.original_key]["progress"]["position"], 731
        )

    def test_verified_relocation_recovers_retired_asset_without_old_path_claim(
        self,
    ) -> None:
        second = self.replacement()
        second_key = self.key(SECOND)
        moved, path = self.relocated_verified_copy()
        self.catalog.ingest([moved], now=203)
        selected = self.catalog.select_exact(self.original_key, FIRST, FIRST + ":0")
        self.assertEqual(Path(selected["source_path"]), path)
        self.assertEqual(Path(selected["library_path"]).resolve(), path)
        self.catalog.ingest([self.first, second], now=204)
        selected = self.catalog.select_exact(self.original_key, FIRST, FIRST + ":0")
        self.assertEqual(Path(selected["source_path"]), path)
        self.assertEqual(self.key(SECOND), second_key)
        self.assertEqual(
            self.catalog.find_path(self.download / second["files"][0]["name"]),
            second_key,
        )
        self.assertFalse(self.asset(SECOND)["available"])

    def test_native_retirement_remains_bound_to_the_previous_location(self) -> None:
        original_path = self.asset(FIRST)["source_path"]
        row = self.native_row(provider=20, watched=0, position=0)
        row["file"] = original_path
        self.native_rows = [row]
        self.controller.import_library()
        replacement_key = self.catalog.find_path(original_path)
        self.assertNotEqual(replacement_key, self.original_key)
        moved, path = self.relocated_verified_copy()
        self.catalog.ingest([moved], now=203)
        selected = self.catalog.select_exact(self.original_key, FIRST, FIRST + ":0")
        self.assertEqual(Path(selected["source_path"]), path)
        self.catalog.ingest([self.first], now=204)
        selected = self.catalog.select_exact(self.original_key, FIRST, FIRST + ":0")
        self.assertEqual(Path(selected["source_path"]), path)
        self.assertEqual(self.catalog.find_path(original_path), replacement_key)

    def test_incomplete_copy_cannot_release_path_retirement(self) -> None:
        second = self.replacement()
        second_key = self.key(SECOND)
        moved, _path = self.relocated_verified_copy(complete=False)
        self.catalog.ingest([moved], now=203)
        with self.assertRaises(self.media.MediaError):
            self.catalog.select_exact(self.original_key, FIRST, FIRST + ":0")
        self.assertEqual(
            self.asset(FIRST)["source_path"],
            str(self.download / self.first["files"][0]["name"]),
        )
        self.assertEqual(
            self.catalog.find_path(self.download / second["files"][0]["name"]),
            second_key,
        )

    def test_owner_replaced_library_path_is_never_overwritten(self) -> None:
        corrected = self.correct_provider()
        library = Path(self.asset(FIRST)["library_path"])
        library.unlink()
        library.write_text("owner replacement")
        self.move_download(self.first, provider=20)
        result = self.catalog.ingest([self.first], now=203)
        self.assertEqual(result["errors"], ["MediaError"])
        self.assertEqual(library.read_text(), "owner replacement")
        with self.assertRaises(self.media.MediaError):
            self.catalog.select_exact(corrected, FIRST, FIRST + ":0")


class NativeReconciliationBoundaryTests(unittest.TestCase):
    """Keep accepted fallback and renewed labels through ordinary reconciliation."""

    setUpClass = classmethod(
        migration_fixture.NativeMigrationCompatibilityTests.setUpClass.__func__
    )
    setUp = migration_fixture.NativeMigrationCompatibilityTests.setUp
    _reload = migration_fixture.NativeMigrationCompatibilityTests._reload
    _controller = migration_fixture.NativeMigrationCompatibilityTests._controller
    _import_migration_rows = (
        migration_fixture.NativeMigrationCompatibilityTests._import_migration_rows
    )
    _assert_migration_progress = (
        migration_fixture.NativeMigrationCompatibilityTests._assert_migration_progress
    )
    _save_id_free_review_history = (
        migration_fixture.NativeMigrationCompatibilityTests._save_id_free_review_history
    )
    _migration_instance = staticmethod(
        migration_fixture.NativeMigrationCompatibilityTests._migration_instance
    )
    _migration_episode = staticmethod(
        migration_fixture.NativeMigrationCompatibilityTests._migration_episode
    )
    _movie_row = staticmethod(
        migration_fixture.NativeMigrationCompatibilityTests._movie_row
    )
    torrent = migration_fixture.NativeMigrationCompatibilityTests.torrent
    rows = migration_fixture.NativeMigrationCompatibilityTests.rows

    def _fallback_movie(
        self, torrent_name: str = "capture.mkv"
    ) -> tuple[Path, dict[str, Any], str]:
        source = self.download / "capture.mkv"
        source.write_bytes(b"fixture-video")
        alias = self.root / "native-library" / "Show.S01E01-E02.mkv"
        alias.parent.mkdir()
        alias.symlink_to(source)
        key = self._save_id_free_review_history(alias)
        item = self.catalog.state["items"][key]
        self.assertEqual(item["media_type"], "movies")
        self.assertEqual(item["identity_basis"], "native_file")
        size = source.stat().st_size
        torrent = {
            "hashString": FIRST,
            "name": torrent_name,
            "downloadDir": str(self.download),
            "files": [{"name": source.name, "length": size, "bytesCompleted": size}],
            "fileStats": [{"wanted": True, "bytesCompleted": size}],
            "status": 6,
            "doneDate": 100,
        }
        self._migration_instance(torrent, 7)
        self.assertNotIn(FIRST, self.catalog.state["sources"])
        self.assertFalse(source.with_suffix(".nfo").exists())
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        self.assertEqual(self.rows(torrent)[0]["content_key"], key)
        self._assert_migration_progress(key, 731, 2)
        self._reload()
        return source, torrent, key

    def _assert_zero_refresh_retires_movie(
        self, source: Path, torrent: dict[str, Any], canonical: str
    ) -> None:
        incomplete = copy.deepcopy(torrent)
        incomplete["files"][0]["bytesCompleted"] = 0
        incomplete["fileStats"][0]["bytesCompleted"] = 0
        incomplete.update(doneDate=0, status=4)
        self.assertEqual(source.stat().st_size, incomplete["files"][0]["length"])
        self._reload()
        self.assertEqual(self.catalog.ingest([incomplete], now=105)["errors"], [])
        self.assertEqual(
            self.catalog.state["torrents"][FIRST]["file_keys"], {"0": canonical}
        )
        current = self.catalog.state["items"][canonical]
        self.assertFalse(current["assets"][FIRST + ":0"]["available"])
        self._assert_migration_progress(canonical, 731, 2)
        with self.assertRaisesRegex(self.media.MediaError, "no_completed_media"):
            self.catalog.select("movies", torrent_hash=FIRST, root=source)

    def test_fallback_movie_survives_native_provider_enrichment(self) -> None:
        source, torrent, key = self._fallback_movie()
        item = self.catalog.state["items"][key]
        movie = self._movie_row(source, item["title"])
        movie.update(year=item["year"], uniqueid={"tmdb": "123"})
        self.assertEqual(self._import_migration_rows({"movies": [movie]}), [])
        canonical = self.catalog.find_path(source)
        self.assertEqual(
            self.media._identity.content_ids(self.catalog.state["items"][canonical]),
            {"tmdb": "123"},
        )
        self._assert_migration_progress(canonical, 731, 2)
        for now in (103, 104):
            self._reload()
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            current = self.rows(torrent)[0]
            self.assertEqual(current["content_key"], canonical)
            self.assertEqual(current["media_type"], "movies")
            self.assertEqual(self.media._identity.content_ids(current), {"tmdb": "123"})
            self._assert_migration_progress(canonical, 731, 2)
            self.assertEqual(
                self.catalog.state["torrents"][FIRST]["file_keys"], {"0": canonical}
            )
            selected = self.catalog.select_manual_file(source)
            self.assertEqual(selected["content_key"], canonical)
            self.assertEqual(selected["torrent_hash"], FIRST)
        self._assert_zero_refresh_retires_movie(source, torrent, canonical)

    def test_fallback_movie_survives_same_title_year_reconciliation(self) -> None:
        source, torrent, key = self._fallback_movie("Capture.2020.mkv")
        item = self.catalog.state["items"][key]
        self.assertEqual(item["year"], 2020)
        alternate = self.download / "second-copy.mkv"
        alternate.write_bytes(b"fixture-video")
        first = self._movie_row(source, item["title"])
        second = self._movie_row(alternate, item["title"])
        second["movieid"] = 2
        self.assertEqual(self._import_migration_rows({"movies": [first, second]}), [])
        canonical = self.catalog.find_path(source)
        self.assertEqual(self.catalog.find_path(alternate), canonical)
        merged = self.catalog.state["items"][canonical]
        self.assertEqual(self.media._identity.content_ids(merged), {})
        self.assertEqual(
            {asset["source_path"] for asset in merged["assets"].values()},
            {str(source), str(alternate)},
        )
        self._assert_migration_progress(canonical, 731, 2)
        for now in (103, 104):
            self._reload()
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            self.assertEqual(self.rows(torrent)[0]["content_key"], canonical)
            self.assertEqual(self.catalog.find_path(alternate), canonical)
            self.assertEqual(
                self.catalog.state["torrents"][FIRST]["file_keys"], {"0": canonical}
            )
            self._assert_migration_progress(canonical, 731, 2)
            selected = self.catalog.select_manual_file(source)
            self.assertEqual(selected["content_key"], canonical)
            self.assertEqual(selected["torrent_hash"], FIRST)
            self.assertEqual(len(self.catalog.state["items"]), 1)
        self._assert_zero_refresh_retires_movie(source, torrent, canonical)

    def test_fresh_replacement_alias_stays_combined_after_ingest(self) -> None:
        for index, alias_name in enumerate(
            ("Show.S01E01-E02.mkv", "Show.S01E01-E03.mkv")
        ):
            with self.subTest(alias=alias_name):
                if index:
                    self.setUp()
                name = "Show.S01E01.mkv"
                first = self.torrent(FIRST, "Show", [name])
                self._migration_instance(first, 7)
                source = self.download / name
                alias = self.root / "native-library" / "Show.S01E01-E02.mkv"
                alias.parent.mkdir()
                alias.symlink_to(source)
                old = self._migration_episode(alias, "Show", position=731, count=2)
                self.assertEqual(self._import_migration_rows({"episodes": [old]}), [])
                self.assertEqual(self.catalog.ingest([first], now=102)["errors"], [])
                self.assertTrue(self.rows(first)[0]["ambiguous"])
                second = self.torrent(SECOND, "Show", [name])
                self._migration_instance(second, 8)
                second["addedDate"] = 20
                self.assertEqual(self.catalog.ingest([second], now=103)["errors"], [])
                self.assertFalse(self.rows(second)[0]["ambiguous"])
                self.assertEqual(
                    self.catalog.select("series", torrent_hash=SECOND, root=source)[
                        "torrent_hash"
                    ],
                    SECOND,
                )
                observed_alias = alias.with_name(alias_name)
                if observed_alias != alias:
                    observed_alias.symlink_to(source)
                fresh = self._migration_episode(
                    observed_alias, "Show", native_id=3, position=123, count=0
                )
                fresh["lastplayed"] = "2026-01-02 12:00:00"
                self.assertEqual(self._import_migration_rows({"episodes": [fresh]}), [])
                current = self.rows(second)[0]
                canonical = current["content_key"]
                self.assertTrue(current["ambiguous"])
                self._assert_migration_progress(canonical, 123, 0)
                for now in (104, 105):
                    self._reload()
                    self.assertEqual(
                        self.catalog.ingest([second], now=now)["errors"], []
                    )
                    current = self.rows(second)[0]
                    self.assertEqual(current["content_key"], canonical)
                    self.assertTrue(current["ambiguous"])
                    self.assertEqual(
                        (current["season"], current["episode"]), (None, None)
                    )
                    self._assert_migration_progress(canonical, 123, 0)
                    self.assertEqual(
                        self.catalog.state["torrents"][SECOND]["file_keys"],
                        {"0": canonical},
                    )
                    with self.assertRaisesRegex(
                        self.media.MediaError, "no_completed_media"
                    ):
                        self.catalog.select("series", torrent_hash=SECOND, root=source)
                    self.assertEqual(
                        self.catalog.select_manual_file(source)["content_key"],
                        canonical,
                    )

    def _replacement_with_observed_alias(
        self, *, lastplayed: str = "2026-01-01 12:00:00"
    ) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        name = "Show.S01E01.mkv"
        first = self.torrent(FIRST, "Show", [name])
        self._migration_instance(first, 7)
        source = self.download / name
        alias = self.root / "native-library" / "Show.S01E01-E02.mkv"
        alias.parent.mkdir()
        alias.symlink_to(source)
        observed = self._migration_episode(alias, "Show", position=731, count=2)
        observed["lastplayed"] = lastplayed
        self.assertEqual(self._import_migration_rows({"episodes": [observed]}), [])
        self.assertEqual(self.catalog.ingest([first], now=102)["errors"], [])
        self.assertTrue(self.rows(first)[0]["ambiguous"])
        second = self.torrent(SECOND, "Show", [name])
        self._migration_instance(second, 8)
        second["addedDate"] = 20
        self.assertEqual(self.catalog.ingest([second], now=103)["errors"], [])
        current = self.rows(second)[0]
        self.assertFalse(current["ambiguous"])
        self.assertEqual((current["season"], current["episode"]), (1, 1))
        self.assertEqual(
            self.catalog.select("series", torrent_hash=SECOND, root=source)[
                "torrent_hash"
            ],
            SECOND,
        )
        return source, second, observed

    def _assert_numbered_replacement(
        self, source: Path, torrent: dict[str, Any]
    ) -> None:
        for now in (104, 105):
            self._reload()
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            current = self.rows(torrent)[0]
            self.assertFalse(current["ambiguous"])
            self.assertEqual((current["season"], current["episode"]), (1, 1))
            self.assertEqual(
                self.catalog.state["torrents"][SECOND]["file_keys"],
                {"0": current["content_key"]},
            )
            selected = self.catalog.select("series", torrent_hash=SECOND, root=source)
            self.assertEqual(selected["content_key"], current["content_key"])
            self.assertEqual(selected["torrent_hash"], SECOND)

    def test_reindexed_stale_alias_requires_new_file_history(self) -> None:
        for index, lastplayed in enumerate(("2026-01-01 12:00:00", "")):
            with self.subTest(lastplayed=lastplayed):
                if index:
                    self.setUp()
                source, second, observed = self._replacement_with_observed_alias(
                    lastplayed=lastplayed
                )
                replay = copy.deepcopy(observed)
                replay["episodeid"] = 3
                self.assertEqual(observed["episodeid"], 2)
                self.assertEqual(
                    {key: value for key, value in replay.items() if key != "episodeid"},
                    {
                        key: value
                        for key, value in observed.items()
                        if key != "episodeid"
                    },
                )
                self._import_migration_rows({"episodes": [replay]}, restore=True)
                self._assert_numbered_replacement(source, second)

    def test_losing_alias_does_not_publish_after_batch_arbitration(self) -> None:
        cases = ((False, True), (False, False), (True, True), (True, False))
        for index, (restore, raw_first) in enumerate(cases):
            with self.subTest(restore=restore, raw_first=raw_first):
                if index:
                    self.setUp()
                source, second, observed = self._replacement_with_observed_alias()
                raw = self._migration_episode(
                    source, "Show", native_id=4, position=500, count=2
                )
                raw.update(season=1, episode=1, lastplayed="2026-01-04 12:00:00")
                alias = copy.deepcopy(observed)
                alias.update(episodeid=3, lastplayed="2026-01-02 12:00:00")
                alias["resume"]["position"] = 123
                rows = [raw, alias] if raw_first else [alias, raw]
                controller, writes = self._controller({"episodes": rows})
                try:
                    result = controller.import_library(restore=restore)
                finally:
                    controller.close()
                self.assertEqual(result["episodes"], 2)
                self.assertEqual(result["restored"], int(restore))
                self.assertEqual(len(writes), int(restore))
                if restore:
                    self.assertEqual(writes[0][0], "VideoLibrary.SetEpisodeDetails")
                    self.assertEqual(writes[0][1]["episodeid"], 3)
                    self.assertEqual(
                        writes[0][1]["resume"], {"position": 500, "total": 2400}
                    )
                    self.assertEqual(writes[0][1]["playcount"], 2)
                self._assert_migration_progress(
                    self.rows(second)[0]["content_key"], 500, 2
                )
                self._assert_numbered_replacement(source, second)
                self._assert_migration_progress(
                    self.rows(second)[0]["content_key"], 500, 2
                )

    def test_accepted_alias_survives_verified_same_instance_relocation(self) -> None:
        source, second, observed = self._replacement_with_observed_alias()
        alias = Path(observed["file"])
        fresh = self._migration_episode(
            alias, "Show", native_id=3, position=123, count=0
        )
        fresh["lastplayed"] = "2026-01-02 12:00:00"
        self.assertEqual(self._import_migration_rows({"episodes": [fresh]}), [])
        self.assertEqual(self.catalog.ingest([second], now=104)["errors"], [])
        current = self.rows(second)[0]
        canonical = current["content_key"]
        self.assertTrue(current["ambiguous"])
        self._assert_migration_progress(canonical, 123, 0)
        asset = self.catalog.state["items"][canonical]["assets"][SECOND + ":0"]
        instance = copy.deepcopy(asset["torrent_instance"])
        destination = self.root / "verified-alias-move"
        destination.mkdir()
        moved_source = destination / source.name
        source.rename(moved_source)
        alias.unlink()
        alias.symlink_to(moved_source)
        moved = copy.deepcopy(second)
        moved["downloadDir"] = str(destination)
        self.assertTrue(
            self.media._torrent_module.verified_asset_relocation(
                asset, moved, moved_source
            )
        )
        for now in (105, 106):
            self._reload()
            self.assertEqual(self.catalog.ingest([moved], now=now)["errors"], [])
            current = self.rows(moved)[0]
            self.assertEqual(current["content_key"], canonical)
            self.assertTrue(current["ambiguous"])
            self.assertEqual((current["season"], current["episode"]), (None, None))
            self._assert_migration_progress(canonical, 123, 0)
            asset = self.catalog.state["items"][canonical]["assets"][SECOND + ":0"]
            self.assertEqual(asset["torrent_instance"], instance)
            self.assertEqual(Path(asset["source_path"]), moved_source)
            self.assertEqual(alias.resolve(), moved_source)
            self.assertEqual(
                self.catalog.state["torrents"][SECOND]["file_keys"], {"0": canonical}
            )
            with self.assertRaisesRegex(self.media.MediaError, "no_completed_media"):
                self.catalog.select("series", torrent_hash=SECOND, root=moved_source)
            selected = self.catalog.select_manual_file(moved_source)
            self.assertEqual(selected["content_key"], canonical)
            self.assertEqual(selected["resume"]["position"], 123)
            self.assertEqual(selected["resume"]["playcount"], 0)

    def test_relocated_movie_fallback_refresh_retires_incomplete_asset(self) -> None:
        original_name = "Show.S01E01-E02.mkv"
        source = self.download / original_name
        source.write_bytes(b"fixture-video")
        self._save_id_free_review_history(source)
        torrent = self.torrent(FIRST, original_name, [original_name], kind="movies")
        self._migration_instance(torrent, 7)
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        current = self.rows(torrent)[0]
        canonical = current["content_key"]
        self.assertEqual(current["media_type"], "movies")
        self._assert_migration_progress(canonical, 731, 2)
        progress = copy.deepcopy(current["progress"])
        asset = self.catalog.state["items"][canonical]["assets"][FIRST + ":0"]
        library = Path(asset["library_path"])
        self.assertIn("S01E01-E02", library.name)
        instance = copy.deepcopy(asset["torrent_instance"])
        renamed = self.download / "capture.mkv"
        source.rename(renamed)
        moved = copy.deepcopy(torrent)
        moved["name"] = renamed.name
        moved["files"][0]["name"] = renamed.name
        self.assertTrue(
            self.media._torrent_module.verified_asset_relocation(asset, moved, renamed)
        )
        self.assertEqual(self.catalog.ingest([moved], now=103)["errors"], [])
        self.assertEqual(self.rows(moved)[0]["content_key"], canonical)
        self.assertEqual(library.resolve(), renamed)
        self.assertTrue(
            self.catalog.state["items"][canonical]["assets"][FIRST + ":0"]["available"]
        )
        self.catalog.register_source({"hash": FIRST, "media_type": "auto"})
        incomplete = copy.deepcopy(moved)
        incomplete["files"][0]["bytesCompleted"] = 0
        incomplete["fileStats"][0]["bytesCompleted"] = 0
        incomplete.update(doneDate=0, status=4)
        self.assertEqual(renamed.stat().st_size, incomplete["files"][0]["length"])
        for now in (104, 105):
            self._reload()
            self.assertEqual(self.catalog.ingest([incomplete], now=now)["errors"], [])
            self.assertEqual(
                self.catalog.state["torrents"][FIRST]["file_keys"], {"0": canonical}
            )
            self.assertEqual(self.catalog.find_path(renamed), canonical)
            current = self.catalog.state["items"][canonical]
            self.assertEqual(current["media_type"], "movies")
            self.assertEqual(current["progress"], progress)
            asset = current["assets"][FIRST + ":0"]
            self.assertEqual(asset["torrent_instance"], instance)
            self.assertEqual(Path(asset["source_path"]), renamed)
            self.assertFalse(asset["available"])
            self.assertTrue(asset["known_incomplete"])
            with self.assertRaisesRegex(self.media.MediaError, "no_completed_media"):
                self.catalog.select("movies", torrent_hash=FIRST, root=renamed)
        self._assert_relocated_movie_restart_refresh()

    def _completed_movie_move_for_restart(
        self,
    ) -> tuple[dict[str, Any], str, dict[str, Any], dict[str, Any], Path]:
        original_name = "Show.S01E01-E02.mkv"
        source = self.download / original_name
        source.write_bytes(b"fixture-video")
        self._save_id_free_review_history(source)
        torrent = self.torrent(FIRST, original_name, [original_name], kind="movies")
        self._migration_instance(torrent, 7)
        self.assertEqual(self.catalog.ingest([torrent], now=102)["errors"], [])
        current = self.rows(torrent)[0]
        canonical = current["content_key"]
        self.assertEqual(current["media_type"], "movies")
        self._assert_migration_progress(canonical, 731, 2)
        progress = copy.deepcopy(current["progress"])
        asset = self.catalog.state["items"][canonical]["assets"][FIRST + ":0"]
        library = Path(asset["library_path"])
        self.assertIn("S01E01-E02", library.name)
        instance = copy.deepcopy(asset["torrent_instance"])
        renamed = self.download / "capture.mkv"
        source.rename(renamed)
        moved = copy.deepcopy(torrent)
        moved["name"] = renamed.name
        moved["files"][0]["name"] = renamed.name
        self.assertTrue(
            self.media._torrent_module.verified_asset_relocation(asset, moved, renamed)
        )
        self.assertEqual(self.catalog.ingest([moved], now=103)["errors"], [])
        self.assertEqual(self.rows(moved)[0]["content_key"], canonical)
        self.assertEqual(library.resolve(), renamed)
        self.assertTrue(
            self.catalog.state["items"][canonical]["assets"][FIRST + ":0"]["available"]
        )
        return moved, canonical, progress, instance, renamed

    def _assert_relocated_movie_restart_refresh(self) -> None:
        with self.subTest(daemon_restart=True):
            self.setUp()
            moved, canonical, progress, instance, renamed = (
                self._completed_movie_move_for_restart()
            )
            restarted = copy.deepcopy(moved)
            restarted.update(
                id=17,
                _daemon_epoch="00000000-0000-4000-8000-000000000002:789:123",
            )
            self.assertEqual(restarted["addedDate"], moved["addedDate"])
            incoming = self.media._torrent_module.asset_instance(restarted)
            self.assertFalse(
                self.media._torrent_module.new_asset_instance(instance, incoming)
            )
            self.assertEqual(self.catalog.ingest([restarted], now=104)["errors"], [])
            self.assertEqual(self.rows(restarted)[0]["content_key"], canonical)
            reconciled = self.catalog.state["items"][canonical]["assets"][FIRST + ":0"]
            self.assertEqual(reconciled["torrent_instance"], incoming)
            self.assertEqual(Path(reconciled["source_path"]), renamed)
            self._assert_migration_progress(canonical, 731, 2)
            instance = copy.deepcopy(incoming)
            self.catalog.register_source({"hash": FIRST, "media_type": "auto"})
            incomplete = copy.deepcopy(restarted)
            incomplete["files"][0]["bytesCompleted"] = 0
            incomplete["fileStats"][0]["bytesCompleted"] = 0
            incomplete.update(doneDate=0, status=4)
            self.assertEqual(renamed.stat().st_size, incomplete["files"][0]["length"])
            for now in (105, 106):
                self._reload()
                self.assertEqual(
                    self.catalog.ingest([incomplete], now=now)["errors"], []
                )
                self.assertEqual(
                    self.catalog.state["torrents"][FIRST]["file_keys"], {"0": canonical}
                )
                self.assertEqual(self.catalog.find_path(renamed), canonical)
                current = self.catalog.state["items"][canonical]
                self.assertEqual(current["media_type"], "movies")
                self.assertEqual(current["progress"], progress)
                asset = current["assets"][FIRST + ":0"]
                self.assertEqual(asset["torrent_instance"], instance)
                self.assertEqual(Path(asset["source_path"]), renamed)
                self.assertFalse(asset["available"])
                self.assertTrue(asset["known_incomplete"])
                with self.assertRaisesRegex(
                    self.media.MediaError, "no_completed_media"
                ):
                    self.catalog.select("movies", torrent_hash=FIRST, root=renamed)

    def _assert_current_combined(
        self, torrent: dict[str, Any], canonical: str, position: int, count: int = 0
    ) -> None:
        current = self.rows(torrent)[0]
        self.assertEqual(current["content_key"], canonical)
        self.assertTrue(current["ambiguous"])
        self.assertEqual((current["season"], current["episode"]), (None, None))
        self._assert_migration_progress(canonical, position, count)
        digest = torrent["hashString"]
        self.assertEqual(
            self.catalog.state["torrents"][digest]["file_keys"], {"0": canonical}
        )
        path = Path(torrent["downloadDir"]) / torrent["files"][0]["name"]
        with self.assertRaisesRegex(self.media.MediaError, "no_completed_media"):
            self.catalog.select("series", torrent_hash=digest, root=path)

    def test_equal_fresh_native_rows_preserve_alias_in_both_orders(self) -> None:
        cases = ((False, True), (False, False), (True, True), (True, False))
        for index, (restore, raw_first) in enumerate(cases):
            with self.subTest(restore=restore, raw_first=raw_first):
                if index:
                    self.setUp()
                source, torrent, observed = self._replacement_with_observed_alias()
                alias = Path(observed["file"])
                raw = self._migration_episode(
                    source, "Show", native_id=4, position=123, count=0
                )
                raw.update(season=1, episode=1, lastplayed="2026-01-02 12:00:00")
                fresh = self._migration_episode(
                    alias, "Show", native_id=3, position=123, count=0
                )
                fresh["lastplayed"] = raw["lastplayed"]
                self.assertEqual(raw["resume"], fresh["resume"])
                rows = [raw, fresh] if raw_first else [fresh, raw]
                self.assertEqual(
                    self._import_migration_rows({"episodes": rows}, restore=restore),
                    [],
                )
                canonical = self.rows(torrent)[0]["content_key"]
                bindings = [
                    asset["native_label_binding"]
                    for asset in self.catalog.state["items"][canonical][
                        "assets"
                    ].values()
                    if asset.get("native_label_binding", {}).get("library_path")
                    == str(alias)
                ]
                self.assertEqual(len(bindings), 1)
                self.assertEqual(bindings[0]["torrent_hash"], SECOND)
                for now in (105, 106):
                    self._reload()
                    self.assertEqual(
                        self.catalog.ingest([torrent], now=now)["errors"], []
                    )
                    self._assert_current_combined(torrent, canonical, 123)

    def _move_accepted_label(self, *, distinct_alias: bool = False) -> dict[str, Any]:
        source, torrent, observed = self._replacement_with_observed_alias()
        original_alias = Path(observed["file"])
        alias = original_alias
        if distinct_alias:
            alias = original_alias.with_name("Show.S01E01-E03.mkv")
            alias.symlink_to(source)
            self.assertNotEqual(alias, original_alias)
        fresh = self._migration_episode(
            alias, "Show", native_id=3, position=123, count=0
        )
        fresh["lastplayed"] = "2026-01-02 12:00:00"
        self.assertEqual(self._import_migration_rows({"episodes": [fresh]}), [])
        self.assertEqual(self.catalog.ingest([torrent], now=104)["errors"], [])
        canonical = self.rows(torrent)[0]["content_key"]
        self._assert_current_combined(torrent, canonical, 123)
        asset = self.catalog.state["items"][canonical]["assets"][SECOND + ":0"]
        instance = copy.deepcopy(asset["torrent_instance"])
        destination = self.root / "accepted-label-move"
        destination.mkdir()
        moved_source = destination / source.name
        source.rename(moved_source)
        alias.unlink()
        alias.symlink_to(moved_source)
        moved = copy.deepcopy(torrent)
        moved["downloadDir"] = str(destination)
        self.assertTrue(
            self.media._torrent_module.verified_asset_relocation(
                asset, moved, moved_source
            )
        )
        self.assertEqual(self.catalog.ingest([moved], now=105)["errors"], [])
        self._assert_current_combined(moved, canonical, 123)
        return {
            "source": source,
            "alias": alias,
            "fresh": fresh,
            "torrent": moved,
            "moved_source": moved_source,
            "canonical": canonical,
            "instance": instance,
        }

    def test_renewed_alias_survives_relocation_and_daemon_restart(self) -> None:
        moved = self._move_accepted_label()
        torrent = copy.deepcopy(moved["torrent"])
        torrent.update(
            id=17, _daemon_epoch="00000000-0000-4000-8000-000000000002:789:123"
        )
        self.assertEqual(torrent["addedDate"], moved["torrent"]["addedDate"])
        incoming = self.media._torrent_module.asset_instance(torrent)
        self.assertFalse(
            self.media._torrent_module.new_asset_instance(moved["instance"], incoming)
        )
        canonical = moved["canonical"]
        for now in (106, 107):
            self._reload()
            self.assertEqual(self.catalog.ingest([torrent], now=now)["errors"], [])
            self._assert_current_combined(torrent, canonical, 123)
            asset = self.catalog.state["items"][canonical]["assets"][SECOND + ":0"]
            self.assertEqual(asset["torrent_instance"], incoming)
            self.assertEqual(Path(asset["source_path"]), moved["moved_source"])
            self.assertIn(
                {**moved["instance"], "source_path": str(moved["source"])},
                asset["retired_instances"],
            )

    def test_winning_alias_reconciles_metadata_after_older_raw_row(self) -> None:
        cases = ((False, True), (False, False), (True, True), (True, False))
        for index, (restore, raw_first) in enumerate(cases):
            with self.subTest(restore=restore, raw_first=raw_first):
                if index:
                    self.setUp()
                source, torrent, observed = self._replacement_with_observed_alias()
                raw = self._migration_episode(
                    source, "Show", native_id=4, position=731, count=2
                )
                raw.update(season=1, episode=1)
                fresh = self._migration_episode(
                    Path(observed["file"]), "Show", native_id=3, position=123, count=0
                )
                fresh["lastplayed"] = "2026-01-02 12:00:00"
                rows = [raw, fresh] if raw_first else [fresh, raw]
                writes = self._import_migration_rows(
                    {"episodes": rows}, restore=restore
                )
                canonical = self.rows(torrent)[0]["content_key"]
                self._assert_current_combined(torrent, canonical, 123)
                anchor = self.media._identity.last_watched_episode(
                    self.catalog.state["items"]
                )
                self.assertNotEqual(anchor and anchor["content_key"], canonical)
                self.assertEqual(len(writes), int(restore))
                if restore:
                    method, params = writes[0]
                    self.assertEqual(method, "VideoLibrary.SetEpisodeDetails")
                    self.assertEqual(
                        params,
                        {
                            "episodeid": 4,
                            "playcount": 0,
                            "resume": {"position": 123, "total": 2400},
                            "lastplayed": "2026-01-02 12:00:00",
                        },
                    )

    def _save_latest_moved_history(self, moved: dict[str, Any]) -> dict[str, Any]:
        latest = {
            "file": str(moved["moved_source"]),
            "playcount": 2,
            "lastplayed": "2026-01-03 12:00:00",
            "resume": {"position": 999, "total": 2400},
        }
        controller, writes = self._controller({})
        try:
            result = controller.import_file_history([latest])
        finally:
            controller.close()
        self.assertEqual(result["files"], 1)
        self.assertEqual(writes, [])
        self._assert_migration_progress(moved["canonical"], 999, 2)
        self._reload()
        return latest

    def _import_relocated_alias(
        self, row: dict[str, Any], *, file_history: bool
    ) -> tuple[dict[str, Any], list[Any]]:
        controller, writes = self._controller({"episodes": [row]})
        try:
            if file_history:
                history = {
                    name: row[name]
                    for name in ("file", "playcount", "lastplayed", "resume")
                }
                result = controller.import_file_history([history])
            else:
                result = controller.import_library(restore=True)
        finally:
            controller.close()
        return result, writes

    def _assert_relocated_alias_owner(
        self,
        moved: dict[str, Any],
        keys_before: set[str],
        position: int,
        count: int,
    ) -> None:
        canonical, alias = moved["canonical"], moved["alias"]
        self.assertEqual(set(self.catalog.state["items"]), keys_before)
        self.assertEqual(self.catalog.native_path_owner(alias)[0], canonical)
        self._assert_current_combined(moved["torrent"], canonical, position, count)
        anchor = self.media._identity.last_watched_episode(self.catalog.state["items"])
        self.assertNotEqual(anchor and anchor["content_key"], canonical)
        item = self.catalog.state["items"][canonical]
        asset = item["assets"][SECOND + ":0"]
        self.assertEqual(Path(asset["source_path"]), moved["moved_source"])
        self.assertEqual(asset["torrent_instance"], moved["instance"])
        owners = [
            key
            for key, row in self.catalog.state["items"].items()
            if SECOND + ":0" in row["assets"]
            and not row["assets"][SECOND + ":0"].get("superseded_by")
            and not row["assets"][SECOND + ":0"].get("superseded_asset_id")
        ]
        self.assertEqual(owners, [canonical])
        labels = [
            row
            for row in item["assets"].values()
            if row.get("native_label_binding", {}).get("library_path") == str(alias)
        ]
        self.assertTrue(labels)
        self.assertTrue(all(not row.get("superseded_by") for row in labels))

    def test_relocated_alias_keeps_owner_for_native_history_ingress(self) -> None:
        cases = (
            ("dangling", True),
            ("deleted", False),
            ("retargeted", False),
            ("retargeted", True),
        )
        for index, (alias_state, file_history) in enumerate(cases):
            with self.subTest(alias_state=alias_state, file_history=file_history):
                if index:
                    self.setUp()
                moved = self._move_accepted_label(distinct_alias=True)
                latest = self._save_latest_moved_history(moved)
                canonical = moved["canonical"]
                keys_before = set(self.catalog.state["items"])
                progress = copy.deepcopy(
                    self.catalog.state["items"][canonical]["progress"]
                )
                row = self._relocated_alias_observation(moved, alias_state)
                self._reload()
                result, writes = self._import_relocated_alias(
                    row, file_history=file_history
                )
                self.assertEqual(result["files" if file_history else "episodes"], 1)
                if alias_state == "deleted":
                    self.assertEqual(result["restored"], 1)
                    self.assertEqual(len(writes), 1)
                    method, params = writes[0]
                    self.assertEqual(method, "VideoLibrary.SetEpisodeDetails")
                    self.assertEqual(
                        params,
                        {
                            "episodeid": 17,
                            "playcount": latest["playcount"],
                            "resume": latest["resume"],
                            "lastplayed": latest["lastplayed"],
                        },
                    )
                else:
                    self.assertEqual(writes, [])
                position, count = (1200, 3) if alias_state == "retargeted" else (999, 2)
                self._assert_relocated_alias_owner(moved, keys_before, position, count)
                actual = self.catalog.state["items"][canonical]["progress"]
                if alias_state == "retargeted":
                    self.assertGreater(actual["lastplayed"], progress["lastplayed"])
                else:
                    self.assertEqual(actual, progress)
                self._reload()
                self._assert_relocated_alias_owner(moved, keys_before, position, count)

    def _relocated_alias_observation(
        self, moved: dict[str, Any], alias_state: str
    ) -> dict[str, Any]:
        alias = moved["alias"]
        row = copy.deepcopy(moved["fresh"])
        row.update(episodeid=17, season=1, episode=1)
        if alias_state == "retargeted":
            self.assertEqual(alias.resolve(), moved["moved_source"])
            row.update(playcount=3, lastplayed="2026-01-04 12:00:00")
            row["resume"] = {"position": 1200, "total": 2400}
        else:
            alias.unlink()
            if alias_state == "dangling":
                # Keep the external alias's original target after the move.
                alias.symlink_to(moved["source"])
                self.assertTrue(alias.is_symlink())
            self.assertFalse(alias.exists())
        return row

    @staticmethod
    def _isolation_episode_nfo(path: Path, provider: int) -> None:
        path.with_suffix(".nfo").write_text(
            "<episodedetails><title>Pilot</title><season>1</season><episode>1</episode>"
            f'<uniqueid type="tvdb">{provider}</uniqueid></episodedetails>'
        )

    def _competing_numbered_episode(
        self,
        current: dict[str, Any],
        *,
        lastplayed: str = "2026-01-04 12:00:00",
    ) -> dict[str, Any]:
        relative = "competing/Show.S01E01.mkv"
        torrent = self.torrent("c" * 40, "Show", [relative])
        self._migration_instance(torrent, 9)
        source = self.download / relative
        self._isolation_episode_nfo(source, 10)
        self.assertEqual(self.catalog.ingest([current, torrent], now=106)["errors"], [])
        canonical = self.rows(torrent)[0]["content_key"]
        row = self._migration_episode(
            source, "Show", native_id=50, position=555, count=0
        )
        row.update(season=1, episode=1, uniqueid={"tvdb": "10"}, lastplayed=lastplayed)
        self.assertEqual(self._import_migration_rows({"episodes": [row]}), [])
        self.assertEqual(self.rows(torrent)[0]["content_key"], canonical)
        self._assert_migration_progress(canonical, 555, 0)
        self.assertEqual(
            self.catalog.select("series", torrent_hash="c" * 40, root=source)[
                "content_key"
            ],
            canonical,
        )
        return {"torrent": torrent, "source": source, "canonical": canonical}

    def _assert_competing_episode_isolated(
        self,
        combined: dict[str, Any],
        competing: dict[str, Any],
        position: int,
        count: int,
    ) -> None:
        canonical = combined["canonical"]
        numbered_key = competing["canonical"]
        self.assertNotEqual(canonical, numbered_key)
        self._assert_current_combined(combined["torrent"], canonical, position, count)
        numbered = self.rows(competing["torrent"])[0]
        self.assertEqual(numbered["content_key"], numbered_key)
        self.assertFalse(numbered["ambiguous"])
        self.assertEqual((numbered["season"], numbered["episode"]), (1, 1))
        self.assertEqual(self.media._identity.content_ids(numbered), {"tvdb": "10"})
        self._assert_migration_progress(numbered_key, 555, 0)
        self.assertEqual(
            self.catalog.state["torrents"]["c" * 40]["file_keys"],
            {"0": numbered_key},
        )
        self.assertEqual(self.catalog.find_path(competing["source"]), numbered_key)
        selected = self.catalog.select(
            "series", torrent_hash="c" * 40, root=competing["source"]
        )
        self.assertEqual(selected["content_key"], numbered_key)
        self.assertEqual(selected["torrent_hash"], "c" * 40)
        self.assertEqual(selected["resume"]["position"], 555)
        manual = self.catalog.select_manual_file(combined["moved_source"])
        self.assertEqual(manual["content_key"], canonical)
        self.assertEqual(manual["resume"]["position"], position)
        self.assertEqual(manual["resume"]["playcount"], count)
        self.assertNotIn(
            "c" * 40 + ":0", self.catalog.state["items"][canonical]["assets"]
        )

    def test_relocated_alias_preserves_competing_numbered_episode(self) -> None:
        for index, alias_state in enumerate(("moved", "deleted", "dangling")):
            with self.subTest(alias_state=alias_state):
                if index:
                    self.setUp()
                moved = self._move_accepted_label(distinct_alias=True)
                latest = self._save_latest_moved_history(moved)
                competing = self._competing_numbered_episode(moved["torrent"])
                self.assertNotEqual(moved["canonical"], competing["canonical"])
                row = copy.deepcopy(moved["fresh"])
                row.update(episodeid=17, season=1, episode=1, uniqueid={"tvdb": "10"})
                alias = moved["alias"]
                if alias_state != "moved":
                    alias.unlink()
                    if alias_state == "dangling":
                        alias.symlink_to(moved["source"])
                    self.assertFalse(alias.exists())
                self._reload()
                writes = self._import_migration_rows({"episodes": [row]}, restore=True)
                self.assertEqual(
                    writes,
                    [
                        (
                            "VideoLibrary.SetEpisodeDetails",
                            {
                                "episodeid": 17,
                                "playcount": latest["playcount"],
                                "resume": latest["resume"],
                                "lastplayed": latest["lastplayed"],
                            },
                        )
                    ],
                )
                self.assertEqual(
                    self.catalog.native_path_owner(alias)[0], moved["canonical"]
                )
                self._assert_competing_episode_isolated(moved, competing, 999, 2)
                self._reload()
                self.assertEqual(
                    self.catalog.ingest(
                        [moved["torrent"], competing["torrent"]], now=107
                    )["errors"],
                    [],
                )
                self._assert_competing_episode_isolated(moved, competing, 999, 2)

    def test_retargeted_alias_refresh_cannot_absorb_numbered_episode(self) -> None:
        for index, ingress in enumerate(("native", "torrent")):
            with self.subTest(ingress=ingress):
                if index:
                    self.setUp()
                moved = self._move_accepted_label(distinct_alias=True)
                latest = self._save_latest_moved_history(moved)
                competing = self._competing_numbered_episode(moved["torrent"])
                unrelated = self.root / "unrelated-video.mkv"
                unrelated.write_bytes(b"unrelated-video")
                alias = moved["alias"]
                alias.unlink()
                alias.symlink_to(unrelated)
                self.assertNotEqual(alias.resolve(), moved["moved_source"])
                if ingress == "native":
                    raw = self._migration_episode(
                        moved["moved_source"],
                        "Show",
                        native_id=20,
                        position=999,
                        count=2,
                    )
                    raw.update(
                        season=1,
                        episode=1,
                        uniqueid={"tvdb": "10"},
                        lastplayed=latest["lastplayed"],
                    )
                    self._import_migration_rows({"episodes": [raw]}, restore=False)
                else:
                    self._isolation_episode_nfo(moved["moved_source"], 10)
                    self.assertEqual(
                        self.catalog.ingest(
                            [moved["torrent"], competing["torrent"]], now=107
                        )["errors"],
                        [],
                    )
                self.assertEqual(self._import_migration_rows({}), [])
                self._assert_competing_episode_isolated(moved, competing, 999, 2)
                self._reload()
                self.assertEqual(
                    self.catalog.ingest(
                        [moved["torrent"], competing["torrent"]], now=108
                    )["errors"],
                    [],
                )
                self.assertEqual(self._import_migration_rows({}), [])
                self._assert_competing_episode_isolated(moved, competing, 999, 2)

    def _provider_numbered_replacement(self) -> dict[str, Any]:
        name = "Show.S01E01.mkv"
        first = self.torrent(FIRST, "Show", [name])
        self._migration_instance(first, 7)
        source = self.download / name
        original_alias = self.root / "native-library" / "Show.S01E01-E02.mkv"
        original_alias.parent.mkdir()
        original_alias.symlink_to(source)
        old = self._migration_episode(original_alias, "Show", position=731, count=2)
        self.assertEqual(self._import_migration_rows({"episodes": [old]}), [])
        self.assertEqual(self.catalog.ingest([first], now=102)["errors"], [])
        self.assertTrue(self.rows(first)[0]["ambiguous"])
        self._isolation_episode_nfo(source, 20)
        replacement = self.torrent(SECOND, "Show", [name])
        self._migration_instance(replacement, 8)
        replacement["addedDate"] = 20
        self.assertEqual(self.catalog.ingest([replacement], now=103)["errors"], [])
        item = self.rows(replacement)[0]
        self.assertTrue(item["content_key"].startswith("file:"))
        self.assertFalse(item["ambiguous"])
        self.assertEqual(self.media._identity.content_ids(item), {"tvdb": "20"})
        return {
            "torrent": replacement,
            "moved_source": source,
            "canonical": item["content_key"],
            "alias": original_alias,
        }

    def test_fresh_alias_provider_conflict_preserves_numbered_episode(self) -> None:
        combined = self._provider_numbered_replacement()
        competing = self._competing_numbered_episode(
            combined["torrent"], lastplayed="2026-01-01 12:00:00"
        )
        before = self.rows(combined["torrent"])[0]
        self.assertEqual(before["content_key"], combined["canonical"])
        self.assertEqual(self.media._identity.content_ids(before), {"tvdb": "20"})
        fresh_alias = combined["alias"].with_name("Show.S01E01-E03.mkv")
        fresh_alias.symlink_to(combined["moved_source"])
        fresh = self._migration_episode(
            fresh_alias, "Show", native_id=3, position=123, count=0
        )
        fresh["lastplayed"] = "2026-01-02 12:00:00"
        raw = self._migration_episode(
            combined["moved_source"], "Show", native_id=4, position=731, count=2
        )
        raw.update(season=1, episode=1, uniqueid={"tvdb": "10"})
        self.assertEqual(
            self._import_migration_rows({"episodes": [fresh, raw]}, restore=False),
            [],
        )
        self._assert_competing_episode_isolated(combined, competing, 123, 0)
        self._reload()
        self.assertEqual(
            self.catalog.ingest([combined["torrent"], competing["torrent"]], now=107)[
                "errors"
            ],
            [],
        )
        self._assert_competing_episode_isolated(combined, competing, 123, 0)

    def _assert_numbered_without_ingest(
        self, source: Path, torrent: dict[str, Any], expected_key: str
    ) -> None:
        current = self.rows(torrent)[0]
        self.assertFalse(current["ambiguous"])
        self.assertEqual((current["season"], current["episode"]), (1, 1))
        self.assertEqual(current["content_key"], expected_key)
        self.assertEqual(
            self.catalog.state["torrents"][SECOND]["file_keys"], {"0": expected_key}
        )
        self._assert_migration_progress(expected_key, 500, 2)
        selected = self.catalog.select("series", torrent_hash=SECOND, root=source)
        self.assertEqual(selected["content_key"], expected_key)
        self.assertEqual(selected["torrent_hash"], SECOND)

    def test_rejected_distinct_pending_alias_is_numbered_before_ingest(self) -> None:
        cases = ((False, True), (False, False), (True, True), (True, False))
        for index, (restore, raw_first) in enumerate(cases):
            with self.subTest(restore=restore, raw_first=raw_first):
                if index:
                    self.setUp()
                source, second, observed = self._replacement_with_observed_alias()
                expected_key = self.rows(second)[0]["content_key"]
                fresh_path = Path(observed["file"]).with_name("Show.S01E01-E03.mkv")
                fresh_path.symlink_to(source)
                alias = copy.deepcopy(observed)
                alias.update(
                    file=str(fresh_path),
                    episodeid=3,
                    lastplayed="2026-01-02 12:00:00",
                )
                alias["resume"]["position"] = 123
                raw = self._migration_episode(
                    source, "Show", native_id=4, position=500, count=2
                )
                raw.update(season=1, episode=1, lastplayed="2026-01-04 12:00:00")
                rows = [raw, alias] if raw_first else [alias, raw]
                controller, writes = self._controller({"episodes": rows})
                try:
                    result = controller.import_library(restore=restore)
                finally:
                    controller.close()
                self.assertEqual(result["episodes"], 2)
                self.assertEqual(result["restored"], int(restore))
                self.assertEqual(len(writes), int(restore))
                self._assert_numbered_without_ingest(source, second, expected_key)
                self._reload()
                self._assert_numbered_without_ingest(source, second, expected_key)

    def _assert_conflicting_show_keeps_current_asset(
        self, moved: dict[str, Any]
    ) -> None:
        canonical = moved["canonical"]
        self._assert_current_combined(moved["torrent"], canonical, 999, 2)
        item = self.catalog.state["items"][canonical]
        self.assertEqual(item["show_provider_ids"], {"tvdb": "10"})
        asset = item["assets"][SECOND + ":0"]
        self.assertEqual(Path(asset["source_path"]), moved["moved_source"])
        self.assertEqual(asset["torrent_instance"], moved["instance"])
        self.assertTrue(asset["available"])
        owners = [
            key
            for key, row in self.catalog.state["items"].items()
            if SECOND + ":0" in row["assets"]
            and not row["assets"][SECOND + ":0"].get("superseded_by")
            and not row["assets"][SECOND + ":0"].get("superseded_asset_id")
        ]
        self.assertEqual(owners, [canonical])

    def test_deleted_accepted_alias_cannot_transfer_conflicting_show(self) -> None:
        moved = self._move_accepted_label(distinct_alias=True)
        known = copy.deepcopy(moved["fresh"])
        known["tvshowid"] = 10
        show = {"tvshowid": 10, "title": "Show", "uniqueid": {"tvdb": "10"}}
        self.assertEqual(
            self._import_migration_rows(
                {"tvshows": [show], "episodes": [known]}, restore=False
            ),
            [],
        )
        self.assertEqual(
            self.catalog.state["items"][moved["canonical"]]["show_provider_ids"],
            {"tvdb": "10"},
        )
        self._save_latest_moved_history(moved)
        moved["alias"].unlink()
        self.assertFalse(moved["alias"].exists())
        conflicting = copy.deepcopy(known)
        conflicting.update(
            tvshowid=20,
            episodeid=17,
            season=1,
            episode=1,
            playcount=3,
            lastplayed="2026-01-04 12:00:00",
        )
        conflicting["resume"]["position"] = 1200
        other_show = {"tvshowid": 20, "title": "Show", "uniqueid": {"tvdb": "20"}}
        self.assertEqual(
            self._import_migration_rows(
                {"tvshows": [other_show], "episodes": [conflicting]}, restore=False
            ),
            [],
        )
        self._assert_conflicting_show_keeps_current_asset(moved)
        self._reload()
        self._assert_conflicting_show_keeps_current_asset(moved)

    def test_pending_labels_skip_unrelated_ownership_scans(self) -> None:
        source, second, _observed = self._replacement_with_observed_alias()
        key = self.rows(second)[0]["content_key"]
        labels = set()
        identity = self.media._identity
        batch = identity.native_label_batch(self.catalog.state["items"])
        for episode in (3, 4, 5):
            alias = self.root / "native-library" / f"Show.S01E01-E0{episode}.mkv"
            alias.symlink_to(source)
            labels.add(str(alias))
            batch["pending"].append(
                (
                    key,
                    {
                        "file": str(alias),
                        "accepted": True,
                        "native": {
                            "position": 123.0,
                            "total": 2400.0,
                            "playcount": 0,
                            "lastplayed": 1767355200.0,
                        },
                        "previous": {
                            "had_history": True,
                            "lastplayed": 1767268800.0,
                        },
                    },
                )
            )
        state = copy.deepcopy(self.catalog.state)
        instance = self.media._torrent_module.asset_instance
        with patch.object(
            identity, "_native_label_asset", wraps=identity._native_label_asset
        ) as validate_owner:
            for index in range(4):
                unrelated = str(self.download / f"Unrelated{index}.S01E01.mkv")
                self.assertEqual(
                    identity._pending_native_path_labels(
                        state, unrelated, batch, instance
                    ),
                    set(),
                )
            unrelated_scans = validate_owner.call_count
            validate_owner.reset_mock()
            self.assertEqual(
                identity._pending_native_path_labels(
                    state, str(source), batch, instance
                ),
                labels,
            )
            self.assertEqual(validate_owner.call_count, 3)
        self.assertEqual(state, self.catalog.state)
        self.assertEqual(unrelated_scans, 0)

    def _projection_alias(
        self, source: Path, *, episode: int = -1
    ) -> tuple[Path, dict[str, Any]]:
        """Create a distinct unbound alias whose history loses to January 4."""
        alias = self.root / "native-library" / "Show.S01E01-E03.mkv"
        alias.parent.mkdir(exist_ok=True)
        alias.symlink_to(source)
        row = self._migration_episode(
            alias, "Show", native_id=63, position=123, count=0
        )
        row.update(
            season=1 if episode >= 0 else -1,
            episode=episode,
            lastplayed="2026-01-02 12:00:00",
        )
        return alias, row

    def _projection_raw(
        self,
        source: Path,
        providers: dict[str, str],
        **overrides: Any,
    ) -> dict[str, Any]:
        """Supply ordinary numbering and provider evidence at the real ingress."""
        native_id = overrides.pop("native_id", 64)
        episode = overrides.pop("episode", 1)
        position = overrides.pop("position", 500)
        count = overrides.pop("count", 2)
        lastplayed = overrides.pop("lastplayed", "2026-01-04 12:00:00")
        if overrides:
            message = "Unknown projection keyword"
            raise TypeError(message)
        row = self._migration_episode(
            source, "Show", native_id=native_id, position=position, count=count
        )
        row.update(
            season=1,
            episode=episode,
            uniqueid=providers,
            lastplayed=lastplayed,
        )
        return row

    def _assert_projection_winner(
        self,
        torrent: dict[str, Any],
        key: str,
        source: Path,
        providers: dict[str, str],
        **overrides: Any,
    ) -> bytes:
        """Check immediate persisted identity, selection, progress and full NFO fields."""
        position = overrides.pop("position", 500)
        lastplayed = overrides.pop("lastplayed", "2026-01-04 12:00:00")
        if overrides:
            message = "Unknown projection keyword"
            raise TypeError(message)
        item = self.catalog.state["items"][key]
        digest = torrent["hashString"]
        self.assertEqual(self.rows(torrent)[0]["content_key"], key)
        self.assertEqual(
            self.catalog.state["torrents"][digest]["file_keys"], {"0": key}
        )
        self.assertEqual(self.catalog.find_path(source), key)
        self.assertFalse(item["ambiguous"])
        self.assertEqual((item["season"], item["episode"]), (1, 1))
        self.assertEqual(self.media._identity.content_ids(item), providers)
        self.assertEqual(
            item["progress"],
            {
                "position": float(position),
                "total": 2400.0,
                "playcount": 2,
                "lastplayed": self.media._played_at(lastplayed),
            },
        )
        selected = self.catalog.select("series", torrent_hash=digest, root=source)
        self.assertEqual(selected["content_key"], key)
        self.assertEqual(selected["torrent_hash"], digest)
        self.assertEqual(selected["resume"], item["progress"])
        asset = item["assets"][digest + ":0"]
        self.assertEqual(asset["source_path"], str(source))
        self.assertFalse(asset.get("superseded_by"))
        self.assertFalse(asset.get("superseded_asset_id"))
        data = Path(asset["library_path"]).with_suffix(".nfo").read_bytes()
        nfo = self.media.parse_nfo(data)
        self.assertEqual(nfo.findtext("title"), item["title"])
        self.assertEqual((nfo.findtext("season"), nfo.findtext("episode")), ("1", "1"))
        self.assertEqual(
            {
                node.get("type"): node.text
                for node in nfo.findall("uniqueid")
                if node.get("type") in self.media.PROVIDERS
            },
            providers,
        )
        self.assertEqual(nfo.findtext("playcount"), "2")
        self.assertEqual(float(nfo.findtext("resume/position")), float(position))
        self.assertEqual(float(nfo.findtext("resume/total")), 2400.0)
        self.assertEqual(nfo.findtext("lastplayed"), lastplayed)
        return data

    def _assert_projection_alias_unpublished(self, alias: Path) -> None:
        """Keep losing alias observations without publishing an asset or label witness."""
        self.assertFalse(
            any(
                asset.get("library_path") == str(alias)
                for item in self.catalog.state["items"].values()
                for asset in item["assets"].values()
            )
        )

    def test_losing_alias_preserves_partial_provider_union_and_final_nfo(self) -> None:
        """Providerless and partial raw rows keep a distinct provider-10 history."""
        cases = [
            (providers, restore, raw_first)
            for providers in ({}, {"imdb": "tt20"})
            for restore in (False, True)
            for raw_first in (False, True)
        ]
        for index, (providers, restore, raw_first) in enumerate(cases):
            with self.subTest(
                providers=providers, restore=restore, raw_first=raw_first
            ):
                if index:
                    self.setUp()
                self._case_losing_alias_provider_union(
                    providers, restore=restore, raw_first=raw_first
                )

    def test_losing_numbered_alias_cannot_replace_winning_raw_episode(self) -> None:
        """A stale alias's episode 2 cannot overwrite the raw episode 1 winner."""
        cases = [
            (restore, raw_first)
            for restore in (False, True)
            for raw_first in (False, True)
        ]
        for index, (restore, raw_first) in enumerate(cases):
            with self.subTest(restore=restore, raw_first=raw_first):
                if index:
                    self.setUp()
                source, torrent, _observed = self._replacement_with_observed_alias()
                key = self.rows(torrent)[0]["content_key"]
                alias, stale = self._projection_alias(source, episode=2)
                raw = self._projection_raw(source, {})
                self._import_migration_rows(
                    {"episodes": [raw, stale] if raw_first else [stale, raw]},
                    restore=restore,
                )
                data = self._assert_projection_winner(torrent, key, source, {})
                self._assert_projection_alias_unpublished(alias)
                self._reload()
                self.assertEqual(
                    self._assert_projection_winner(torrent, key, source, {}), data
                )
                self._assert_projection_alias_unpublished(alias)

    def test_conflicting_numbered_raw_rows_keep_separate_episode_histories(
        self,
    ) -> None:
        """Stale episode 2 has its own identity and cannot inherit episode 1 progress."""
        for index, restore in enumerate((False, True)):
            with self.subTest(restore=restore):
                if index:
                    self.setUp()
                self._case_conflicting_numbered_rows(restore=restore)

    def test_losing_alias_keeps_episode_origin_owner_and_mapping(self) -> None:
        """A rejected promotion leaves the original episode key and no legacy alias."""
        cases = [
            (restore, raw_first)
            for restore in (False, True)
            for raw_first in (False, True)
        ]
        for index, (restore, raw_first) in enumerate(cases):
            with self.subTest(restore=restore, raw_first=raw_first):
                if index:
                    self.setUp()
                name = "Show.S01E01.mkv"
                torrent = self.torrent(SECOND, "Show", [name])
                self._migration_instance(torrent, 8)
                source = self.download / name
                self._isolation_episode_nfo(source, 20)
                self.assertEqual(self.catalog.ingest([torrent], now=103)["errors"], [])
                key = self.rows(torrent)[0]["content_key"]
                self.assertTrue(key.startswith("episode:"))
                seed = self._projection_raw(
                    source,
                    {"tvdb": "20"},
                    native_id=60,
                    position=100,
                    count=1,
                    lastplayed="2026-01-01 12:00:00",
                )
                self._import_migration_rows({"episodes": [seed]}, restore=False)
                keys_before = set(self.catalog.state["items"])
                asset_keys = set(self.catalog.state["items"][key]["assets"])
                alias, stale = self._projection_alias(source)
                raw = self._projection_raw(source, {"tvdb": "20"})
                self._import_migration_rows(
                    {"episodes": [raw, stale] if raw_first else [stale, raw]},
                    restore=restore,
                )
                data = self._assert_projection_winner(
                    torrent, key, source, {"tvdb": "20"}
                )
                for reloaded in (False, True):
                    if reloaded:
                        self._reload()
                    self.assertEqual(set(self.catalog.state["items"]), keys_before)
                    self.assertEqual(
                        set(self.catalog.state["items"][key]["assets"]), asset_keys
                    )
                    self.assertEqual(
                        self._assert_projection_winner(
                            torrent, key, source, {"tvdb": "20"}
                        ),
                        data,
                    )
                    self._assert_projection_alias_unpublished(alias)

    def test_losing_alias_uses_normal_provider_conflict_reconciliation(self) -> None:
        """A valid correction reuses provider 10 without exposing provider 20's asset."""
        cases = [
            (restore, raw_first)
            for restore in (False, True)
            for raw_first in (False, True)
        ]
        for index, (restore, raw_first) in enumerate(cases):
            with self.subTest(restore=restore, raw_first=raw_first):
                if index:
                    self.setUp()
                self._case_losing_alias_reconciliation(
                    restore=restore, raw_first=raw_first
                )

    def _case_losing_alias_provider_union(
        self, providers: dict[str, str], *, restore: bool, raw_first: bool
    ) -> None:
        """Verify one provider union scenario without changing its test parameters."""
        current = self._provider_numbered_replacement()
        source, torrent, key = (
            current["moved_source"],
            current["torrent"],
            current["canonical"],
        )
        seed = self._projection_raw(
            source,
            {"tvdb": "20", "imdb": "tt20"},
            native_id=60,
            position=731,
            lastplayed="2026-01-01 12:00:00",
        )
        self._import_migration_rows({"episodes": [seed]}, restore=False)
        competing = self._competing_numbered_episode(torrent)
        other_key = competing["canonical"]
        other = self.catalog.state["items"][other_key]
        other_progress = copy.deepcopy(other["progress"])
        other_assets = copy.deepcopy(other["assets"])
        instance = copy.deepcopy(
            self.catalog.state["items"][key]["assets"][SECOND + ":0"][
                "torrent_instance"
            ]
        )
        alias, stale = self._projection_alias(source)
        raw = self._projection_raw(source, providers)
        rows = [raw, stale] if raw_first else [stale, raw]
        self._import_migration_rows({"episodes": rows}, restore=restore)
        for reloaded in (False, True):
            if reloaded:
                self._reload()
            data = self._assert_projection_winner(
                torrent, key, source, {"tvdb": "20", "imdb": "tt20"}
            )
            if not reloaded:
                final_nfo = data
            self.assertEqual(data, final_nfo)
            self.assertEqual(
                self.catalog.state["items"][key]["assets"][SECOND + ":0"][
                    "torrent_instance"
                ],
                instance,
            )
            self.assertEqual(
                self.catalog.state["items"][other_key]["progress"],
                other_progress,
            )
            self.assertEqual(
                self.catalog.state["items"][other_key]["assets"], other_assets
            )
            self.assertEqual(
                self.media._identity.content_ids(
                    self.catalog.state["items"][other_key]
                ),
                {"tvdb": "10"},
            )
            self.assertEqual(
                self.catalog.state["torrents"]["c" * 40]["file_keys"],
                {"0": other_key},
            )
            self._assert_projection_alias_unpublished(alias)
        followup = self._projection_raw(
            source,
            providers,
            native_id=65,
            position=600,
            lastplayed="2026-01-05 12:00:00",
        )
        self._import_migration_rows({"episodes": [followup]}, restore=restore)
        self._reload()
        self._assert_projection_winner(
            torrent,
            key,
            source,
            {"tvdb": "20", "imdb": "tt20"},
            position=600,
            lastplayed="2026-01-05 12:00:00",
        )
        self.assertEqual(
            self.catalog.state["items"][other_key]["progress"], other_progress
        )
        self.assertEqual(
            {
                item["content_key"]
                for item in self.catalog.state["items"].values()
                if self.media._identity.content_ids(item).get("tvdb") == "10"
            },
            {other_key},
        )

    def _case_conflicting_numbered_rows(self, *, restore: bool) -> None:
        """Verify one restoration mode keeps conflicting episode histories separate."""
        source, _torrent, _observed = self._replacement_with_observed_alias()
        alias, provisional = self._projection_alias(source)
        fresh = self._projection_raw(source, {"tvdb": "10"})
        stale = self._projection_raw(
            source,
            {"tvdb": "20"},
            native_id=66,
            episode=2,
            position=222,
            count=0,
            lastplayed="2026-01-03 12:00:00",
        )
        writes = self._import_migration_rows(
            {"episodes": [provisional, fresh, stale]}, restore=restore
        )
        keys = {}
        for reloaded in (False, True):
            if reloaded:
                self._reload()
            for provider, episode, position, count, lastplayed in (
                ("10", 1, 500, 2, "2026-01-04 12:00:00"),
                ("20", 2, 222, 0, "2026-01-03 12:00:00"),
            ):
                item = self._assert_numbered_raw_history(
                    provider, episode, position, count, lastplayed
                )
                if reloaded:
                    self.assertEqual(item["content_key"], keys[provider])
                else:
                    keys[provider] = item["content_key"]
            self.assertNotEqual(keys["10"], keys["20"])
            self._assert_projection_alias_unpublished(alias)
        self.assertFalse(
            any(
                params.get("episodeid") == 66
                and params.get("resume", {}).get("position") == 500
                for _method, params in writes
            )
        )

    def _case_losing_alias_reconciliation(
        self, *, restore: bool, raw_first: bool
    ) -> None:
        """Verify one provider correction preserves current asset ownership."""
        current = self._provider_numbered_replacement()
        source, torrent, old_key = (
            current["moved_source"],
            current["torrent"],
            current["canonical"],
        )
        competing = self._competing_numbered_episode(
            torrent, lastplayed="2026-01-03 12:00:00"
        )
        expected_key = competing["canonical"]
        alias, stale = self._projection_alias(source)
        raw = self._projection_raw(source, {"tvdb": "10"})
        self._import_migration_rows(
            {"episodes": [raw, stale] if raw_first else [stale, raw]},
            restore=restore,
        )
        for reloaded in (False, True):
            if reloaded:
                self._reload()
            matches = [
                item
                for item in self.catalog.state["items"].values()
                if self.media._identity.content_ids(item).get("tvdb") == "10"
            ]
            self.assertEqual(len(matches), 1)
            corrected = matches[0]
            self.assertEqual(corrected["content_key"], expected_key)
            self.assertEqual(
                self.media._identity.content_ids(self.catalog.state["items"][old_key]),
                {"tvdb": "20"},
            )
            self._assert_migration_progress(expected_key, 500, 2)
            self.assertEqual(
                self.catalog.state["torrents"]["c" * 40]["file_keys"],
                {"0": expected_key},
            )
            self.assertEqual(
                self.catalog.state["torrents"][SECOND]["file_keys"],
                {"0": old_key},
            )
            self.assertNotIn(SECOND + ":0", corrected["assets"])
            selected = self.catalog.select(
                "series", torrent_hash="c" * 40, root=competing["source"]
            )
            self.assertEqual(selected["content_key"], expected_key)
            self.assertEqual(selected["source_path"], str(competing["source"]))
            self.assertEqual(selected["resume"]["position"], 500)
            with self.assertRaisesRegex(self.media.MediaError, "no_completed_media"):
                self.catalog.select("series", torrent_hash=SECOND, root=source)
            self._assert_projection_alias_unpublished(alias)

    def _assert_numbered_raw_history(
        self, provider: str, episode: int, position: int, count: int, lastplayed: str
    ) -> dict[str, Any]:
        """Return the unique provider item after its unchanged history assertions."""
        matches = [
            item
            for item in self.catalog.state["items"].values()
            if self.media._identity.content_ids(item).get("tvdb") == provider
        ]
        self.assertEqual(len(matches), 1)
        item = matches[0]
        self.assertFalse(item["ambiguous"])
        self.assertEqual((item["season"], item["episode"]), (1, episode))
        self.assertEqual(
            item["progress"],
            {
                "position": float(position),
                "total": 2400.0,
                "playcount": count,
                "lastplayed": self.media._played_at(lastplayed),
            },
        )
        return item

    def _numbered_alias_fixture(self) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        """Create one mapped source before any combined alias exists."""
        name = "Show.S01E01.mkv"
        torrent = self.torrent(FIRST, "Show", [name])
        self._migration_instance(torrent, 7)
        self.assertEqual(self.catalog.ingest([torrent], now=100)["errors"], [])
        source = self.download / name
        raw = self._migration_episode(source, "Show", native_id=60, position=300)
        raw.update(season=1, episode=1, lastplayed="2026-01-01 12:00:00")
        return source, torrent, raw

    def _import_alias_case(self, rows: dict[str, Any], *, accepted: int) -> None:
        """Import only mocked native rows and account for refused aliases."""
        controller, writes = self._controller(rows)
        try:
            result = controller.import_library(restore=False)
        finally:
            controller.close()
        self.assertEqual(result["episodes"], accepted)
        self.assertEqual(writes, [])

    def _assert_ordinary_alias_owner(
        self,
        torrent: dict[str, Any],
        source: Path,
        providers: dict[str, str],
        raw: dict[str, Any],
    ) -> None:
        """Require numbered selection, source ownership and the raw row's history."""
        item = self.rows(torrent)[0]
        key = item["content_key"]
        self.assertFalse(item["ambiguous"])
        self.assertEqual((item["season"], item["episode"]), (1, 1))
        self.assertEqual(self.media._identity.show_ids(item), providers)
        self.assertEqual(
            item["progress"],
            {
                **raw["resume"],
                "playcount": raw["playcount"],
                "lastplayed": self.media._played_at(raw["lastplayed"]),
            },
        )
        digest = torrent["hashString"]
        self.assertEqual(
            self.catalog.state["torrents"][digest]["file_keys"], {"0": key}
        )
        self.assertEqual(self.catalog.find_path(source), key)
        selected = self.catalog.select("series", torrent_hash=digest, root=source)
        self.assertEqual(selected["content_key"], key)
        self.assertEqual(selected["source_path"], str(source))
        self.assertEqual(selected["resume"]["position"], raw["resume"]["position"])

    def test_only_approved_alias_enriches_established_show(self) -> None:
        """A losing alias cannot add provider IDs before the winning alias imports."""
        for index, reverse in enumerate((False, True)):
            with self.subTest(reverse=reverse):
                if index:
                    self.setUp()
                self._case_approved_alias_provider(reverse=reverse)

    def _case_approved_alias_provider(self, *, reverse: bool) -> None:
        """Keep the newest alias's identity and history in either row order."""
        source, torrent, seed = self._numbered_alias_fixture()
        seed["tvshowid"] = 60
        shows = [{"tvshowid": 60, "title": "Show", "uniqueid": {"tvdb": "10"}}]
        self._import_alias_case({"tvshows": shows, "episodes": [seed]}, accepted=1)
        losing_alias, losing = self._projection_alias(source)
        winning_alias = losing_alias.with_name("Show.S01E01-E04.mkv")
        winning_alias.symlink_to(source)
        losing["tvshowid"] = 61
        winning = self._migration_episode(
            winning_alias, "Show", native_id=64, position=456
        )
        winning.update(tvshowid=62, lastplayed="2026-01-03 12:00:00")
        shows.extend(
            [
                {
                    "tvshowid": 61,
                    "title": "Show",
                    "uniqueid": {"tvdb": "10", "imdb": "ttA"},
                },
                {
                    "tvshowid": 62,
                    "title": "Show",
                    "uniqueid": {"tvdb": "10", "imdb": "ttB"},
                },
            ]
        )
        ordered = [winning, losing] if reverse else [losing, winning]
        self._import_alias_case({"tvshows": shows, "episodes": ordered}, accepted=1)
        key = self.rows(torrent)[0]["content_key"]
        for reloaded in (False, True):
            if reloaded:
                self._reload()
            item = self.rows(torrent)[0]
            self.assertEqual(item["content_key"], key)
            self.assertTrue(item["ambiguous"])
            self.assertEqual((item["season"], item["episode"]), (None, None))
            self.assertEqual(
                self.media._identity.show_ids(item), {"tvdb": "10", "imdb": "ttB"}
            )
            self.assertEqual(
                item["progress"],
                {
                    "position": 456.0,
                    "total": 2400.0,
                    "playcount": 0,
                    "lastplayed": self.media._played_at(winning["lastplayed"]),
                },
            )
            self.assertEqual(
                self.catalog.state["torrents"][FIRST]["file_keys"], {"0": key}
            )
            self.assertEqual(self.catalog.find_path(source), key)
            self.assertFalse(
                any(
                    self.media._identity.show_ids(row).get("imdb") == "ttA"
                    for row in self.catalog.state["items"].values()
                )
            )
            self._assert_projection_alias_unpublished(losing_alias)
            self.assertTrue(
                any(
                    asset.get("library_path") == str(winning_alias)
                    and asset.get("native_label_binding")
                    for asset in item["assets"].values()
                )
            )

    def test_retargeted_planned_alias_preserves_both_sources(self) -> None:
        """A link retarget after planning cannot carry A's row into B's history."""
        source, first, seed = self._numbered_alias_fixture()
        second = self.torrent(SECOND, "Show", ["Show.S01E02.mkv"])
        self._migration_instance(second, 8)
        self.assertEqual(self.catalog.ingest([first, second], now=101)["errors"], [])
        other = self.download / "Show.S01E02.mkv"
        other_row = self._migration_episode(other, "Show", native_id=61, position=222)
        other_row.update(season=1, episode=2, lastplayed="2026-01-01 12:00:00")
        self._import_alias_case({"episodes": [seed, other_row]}, accepted=2)
        alias, observed = self._projection_alias(source)
        before = copy.deepcopy(self.catalog.state["items"])
        mappings = {
            digest: copy.deepcopy(self.catalog.state["torrents"][digest]["file_keys"])
            for digest in (FIRST, SECOND)
        }
        planner = self.media._identity.prepare_native_label_plans

        def retarget(
            state: dict[str, Any],
            rows: list[dict[str, Any]],
            batch: dict[str, Any],
            torrents: Any,
            services: dict[str, Any],
        ) -> None:
            planner(state, rows, batch, torrents, services)
            self.assertEqual(set(batch["plans"]), {str(source)})
            plan = batch["plans"][str(source)]
            self.assertEqual(plan["aliases"], {str(alias)})
            self.assertEqual(plan["approved"], {str(alias)})
            alias.unlink()
            alias.symlink_to(other)

        with patch.object(
            self.media._identity, "prepare_native_label_plans", side_effect=retarget
        ) as intercepted:
            self._import_alias_case({"episodes": [observed]}, accepted=0)
        intercepted.assert_called_once()
        self.assertEqual(alias.resolve(), other.resolve())
        self._reload()
        self.assertEqual(set(self.catalog.state["items"]), set(before))
        for key, previous in before.items():
            # The normal batch prunes stale native row IDs before planning.
            previous.pop("native_observations", None)
            current = copy.deepcopy(self.catalog.state["items"][key])
            current.pop("native_observations", None)
            self.assertEqual(current, previous)
        for digest, path in ((FIRST, source), (SECOND, other)):
            key = mappings[digest]["0"]
            self.assertEqual(
                self.catalog.state["torrents"][digest]["file_keys"], mappings[digest]
            )
            self.assertEqual(self.catalog.find_path(path), key)
            self.assertEqual(
                self.catalog.select("series", torrent_hash=digest, root=path)[
                    "content_key"
                ],
                key,
            )
        self._assert_projection_alias_unpublished(alias)

    def test_conflicting_providerless_plan_preserves_numbered_raw_history(self) -> None:
        """A newer alias for another show must not overwrite the valid raw row."""
        for index, reverse in enumerate((False, True)):
            with self.subTest(reverse=reverse):
                if index:
                    self.setUp()
                self._case_conflicting_providerless_plan(reverse=reverse)

    def _case_conflicting_providerless_plan(self, *, reverse: bool) -> None:
        """Refuse show42 while retaining show43 selection and raw history."""
        source, torrent, seed = self._numbered_alias_fixture()
        self._import_alias_case({"episodes": [seed]}, accepted=1)
        self.assertEqual(self.media._identity.show_ids(self.rows(torrent)[0]), {})
        alias, conflicting = self._projection_alias(source)
        conflicting.update(tvshowid=42, lastplayed="2026-01-05 12:00:00")
        raw = self._projection_raw(source, {})
        raw["tvshowid"] = 43
        shows = [
            {"tvshowid": number, "title": "Show", "uniqueid": {"tvdb": str(number)}}
            for number in (42, 43)
        ]
        ordered = [raw, conflicting] if reverse else [conflicting, raw]
        self._import_alias_case({"tvshows": shows, "episodes": ordered}, accepted=1)
        for reloaded in (False, True):
            if reloaded:
                self._reload()
            self._assert_ordinary_alias_owner(torrent, source, {"tvdb": "43"}, raw)
            self._assert_projection_alias_unpublished(alias)
            self.assertFalse(
                any(
                    self.media._identity.show_ids(item).get("tvdb") == "42"
                    for item in self.catalog.state["items"].values()
                )
            )

    def test_unplanned_multi_asset_alias_cannot_promote(self) -> None:
        """Two physical copies cannot bypass source-local label arbitration."""
        for index, reverse in enumerate((False, True)):
            with self.subTest(reverse=reverse):
                if index:
                    self.setUp()
                self._case_unplanned_multi_asset_alias(reverse=reverse)

    def _case_unplanned_multi_asset_alias(self, *, reverse: bool) -> None:
        """Keep both copies numbered and preserve the newest raw history."""
        source, first, seed = self._numbered_alias_fixture()
        second = self.torrent(SECOND, "Show", ["copy/Show.S01E01.mkv"])
        self._migration_instance(second, 8)
        other = self.download / "copy/Show.S01E01.mkv"
        self.assertEqual(self.catalog.ingest([first, second], now=101)["errors"], [])
        self._import_alias_case({"episodes": [seed]}, accepted=1)
        key = self.rows(first)[0]["content_key"]
        self.assertEqual(self.rows(second)[0]["content_key"], key)
        assets = copy.deepcopy(self.catalog.state["items"][key]["assets"])
        self.assertEqual(
            {asset["source_path"] for asset in assets.values()},
            {str(source), str(other)},
        )
        alias, stale = self._projection_alias(source)
        raw = self._projection_raw(source, {})
        ordered = [raw, stale] if reverse else [stale, raw]
        self._import_alias_case({"episodes": ordered}, accepted=1)
        for reloaded in (False, True):
            if reloaded:
                self._reload()
            self.assertEqual(set(self.catalog.state["items"]), {key})
            self.assertEqual(self.catalog.state["items"][key]["assets"], assets)
            self._assert_ordinary_alias_owner(first, source, {}, raw)
            self._assert_ordinary_alias_owner(second, other, {}, raw)
            self._assert_projection_alias_unpublished(alias)


if __name__ == "__main__":
    unittest.main()
