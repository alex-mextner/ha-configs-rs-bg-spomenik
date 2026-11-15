"""Identity enrichment and reset regressions against isolated media catalogues."""

# Preserve nonpackage pytest/unittest discovery and real unittest assertions.
# ruff: noqa: PT009, INP001
import copy
import importlib.util
import tempfile
import unittest
from pathlib import Path
from typing import Any

JsonObject = dict[str, Any]
ROOT = Path(__file__).resolve().parents[2]
EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"


class MediaIdentityTests(unittest.TestCase):
    """Keep unrelated paths separate and reconcile proven aliases without data loss."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "media_identity_regression", ROOT / "scripts/host/ha_kodi_media.py"
        )
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-media-identity-test-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.counter = 0
        self.new_catalog()

    def new_catalog(self) -> None:
        self.counter += 1
        self.catalog = self.media.MediaCatalog(
            self.base / f"state-{self.counter}",
            self.base / f"library-{self.counter}",
            self.base / "torrents",
            minimum_size=1,
        )

    @staticmethod
    def movie(file: str, **changes: Any) -> JsonObject:
        return {
            "movieid": 1,
            "file": file,
            "title": "Original Movie",
            "year": 2000,
            "uniqueid": {},
            "playcount": 1,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 731, "total": 2400},
            **changes,
        }

    def controller(self, rows: JsonObject) -> tuple[Any, list[Any]]:
        writes = []
        fields = {
            "VideoLibrary.GetMovies": "movies",
            "VideoLibrary.GetEpisodes": "episodes",
            "VideoLibrary.GetTVShows": "tvshows",
        }

        def rpc(method: str, arguments: JsonObject) -> JsonObject:
            if method in fields:
                field = fields[method]
                values = copy.deepcopy(rows.get(field, []))
                return {field: values, "limits": {"total": len(values)}}
            if method.startswith("VideoLibrary.Set"):
                writes.append((method, copy.deepcopy(arguments)))
                return {}
            message = "unexpected_fixture_rpc"
            raise RuntimeError(message)

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc, None, None, lambda: True, lambda *_args, **_kwargs: None
            ),
        )
        return controller, writes

    def test_providerless_movie_path_replacement_keeps_history_separate(self) -> None:
        for changes in (
            {"title": "Replacement Movie"},
            {"year": 2020},
            {"title": "Replacement Movie", "year": 2020},
        ):
            with self.subTest(changes=changes):
                self.new_catalog()
                original = self.movie("/missing/reused.mkv")
                rows = {"movies": [original]}
                controller, writes = self.controller(rows)
                controller.import_library()
                original_key = self.catalog.find_path(original["file"])
                rows["movies"] = [
                    {
                        **original,
                        **changes,
                        "movieid": 2,
                        "playcount": 0,
                        "lastplayed": "",
                        "resume": {"position": 0, "total": 2400},
                    }
                ]
                controller.import_library(restore=True)
                replacement_key = self.catalog.find_path(original["file"])
                self.assertNotEqual(replacement_key, original_key)
                self.assertEqual(len(self.catalog.state["items"]), 2)
                self.assertEqual(writes, [])
                self.assertEqual(
                    self.catalog.state["items"][original_key]["progress"]["position"],
                    731,
                )
                self.assertEqual(
                    self.catalog.state["items"][replacement_key]["progress"][
                        "playcount"
                    ],
                    0,
                )

    def test_numeric_movie_titles_are_not_discarded_as_release_years(self) -> None:
        original = self.movie("/missing/reused.mkv", title="1917", year=2019)
        rows = {"movies": [original]}
        controller, writes = self.controller(rows)
        controller.import_library()
        key = self.catalog.find_path(original["file"])
        rows["movies"] = [
            {
                **original,
                "movieid": 2,
                "title": "1984",
                "playcount": 0,
                "lastplayed": "",
                "resume": {"position": 0, "total": 2400},
            }
        ]
        controller.import_library(restore=True)
        self.assertNotEqual(self.catalog.find_path(original["file"]), key)
        self.assertEqual(writes, [])

    def test_providerless_path_cannot_transfer_movie_history_to_episode(self) -> None:
        original = self.movie("/missing/reused.mkv")
        rows = {"movies": [original]}
        controller, writes = self.controller(rows)
        controller.import_library()
        original_key = self.catalog.find_path(original["file"])
        rows.update(
            movies=[],
            episodes=[
                {
                    "episodeid": 2,
                    "file": original["file"],
                    "title": "Pilot",
                    "showtitle": "Different Show",
                    "season": 1,
                    "episode": 1,
                    "uniqueid": {},
                    "playcount": 0,
                    "lastplayed": "",
                    "resume": {"position": 0, "total": 2400},
                }
            ],
        )
        controller.import_library(restore=True)
        replacement_key = self.catalog.find_path(original["file"])
        self.assertNotEqual(replacement_key, original_key)
        self.assertEqual(
            self.catalog.state["items"][replacement_key]["media_type"], "series"
        )
        self.assertEqual(
            self.catalog.state["items"][replacement_key]["progress"]["playcount"], 0
        )
        self.assertEqual(writes, [])

    def test_providerless_episode_path_replacement_checks_episode_number(self) -> None:
        episode = {
            "episodeid": 1,
            "file": "/missing/reused.mkv",
            "title": "Episode",
            "showtitle": "Example Show",
            "season": 1,
            "episode": 1,
            "uniqueid": {},
            "playcount": 1,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 731, "total": 2400},
        }
        rows = {"episodes": [episode]}
        controller, writes = self.controller(rows)
        controller.import_library()
        original_key = self.catalog.find_path(episode["file"])
        rows["episodes"] = [
            {
                **episode,
                "episodeid": 2,
                "episode": 2,
                "playcount": 0,
                "lastplayed": "",
                "resume": {"position": 0, "total": 2400},
            }
        ]
        controller.import_library(restore=True)
        self.assertNotEqual(self.catalog.find_path(episode["file"]), original_key)
        self.assertEqual(writes, [])

    def test_show_provider_enrichment_keeps_queue_and_continuation_together(
        self,
    ) -> None:
        download = self.base / "downloads"
        folder = download / "Example Show"
        folder.mkdir(parents=True)
        files = []
        for episode in range(1, 13):
            path = folder / f"Example.Show.S01E{episode:02d}.mkv"
            done = 1024 if episode <= 2 else 0
            if done:
                path.write_bytes(b"x" * 1024)
            files.append(
                {
                    "name": str(path.relative_to(download)),
                    "length": 1024,
                    "bytesCompleted": done,
                }
            )
        torrent = {
            "id": 7,
            "_daemon_epoch": EPOCH,
            "_rpc_session": "fixture-session",
            "hashString": "a" * 40,
            "name": "Example Show",
            "downloadDir": str(download),
            "status": 4,
            "addedDate": 10,
            "files": files,
            "fileStats": [
                {"wanted": index < 2, "bytesCompleted": row["bytesCompleted"]}
                for index, row in enumerate(files)
            ],
        }
        rows = {
            "episodes": [
                {
                    "episodeid": 1,
                    "file": str(download / files[0]["name"]),
                    "title": "Pilot",
                    "showtitle": "Example Show",
                    "season": 1,
                    "episode": 1,
                    "playcount": 1,
                    "lastplayed": "2026-01-01 12:00:00",
                    "resume": {"position": 0, "total": 2400},
                    "uniqueid": {},
                }
            ]
        }
        controller, _writes = self.controller(rows)
        controller.import_library()
        original_key = self.catalog.find_path(rows["episodes"][0]["file"])
        original_group = self.catalog.state["items"][original_key]["show_key"]
        (folder / "tvshow.nfo").write_text(
            '<tvshow><title>Example Show</title><uniqueid type="tvdb">10</uniqueid></tvshow>'
        )
        self.catalog.register_source(
            {
                "hash": "a" * 40,
                "managed_queue": True,
                "creation_instance": {"id": torrent["id"], "daemon_epoch": EPOCH},
            }
        )
        self.catalog.ingest([torrent], now=100)
        groups = {item["show_key"] for item in self.catalog.state["items"].values()}
        self.assertEqual(groups, {original_group})
        self.assertEqual(self.catalog.select("series")["episode"], 2)
        plan = self.catalog.queue_plan(torrent, free_bytes=1024**3)
        self.assertNotEqual(plan["status"], "ambiguous_episodes")
        self.assertEqual(plan["status"], "plan")
        self.assertTrue(plan["files_wanted"])

    def test_late_provider_bridge_reconciles_assets_references_and_progress(
        self,
    ) -> None:
        first = self.movie(
            "/missing/first.mkv",
            uniqueid={"tmdb": "10"},
            playcount=0,
            lastplayed="",
            resume={"position": 0, "total": 2400},
        )
        second = self.movie(
            "/missing/second.mkv",
            movieid=2,
            title="Translated Movie",
            uniqueid={"imdb": "tt001"},
        )
        rows = {"movies": [first, second]}
        controller, writes = self.controller(rows)
        controller.import_library()
        first_key, second_key = (
            self.catalog.find_path(row["file"]) for row in rows["movies"]
        )
        self.assertNotEqual(first_key, second_key)
        self.catalog.state["torrents"]["fixture"] = {
            "file_keys": {"0": first_key, "1": second_key}
        }
        first["uniqueid"]["imdb"] = "tt001"
        controller.import_library(restore=True)
        self.assertEqual(len(self.catalog.state["items"]), 1)
        key, item = next(iter(self.catalog.state["items"].items()))
        self.assertEqual(item["provider_ids"], {"tmdb": "10", "imdb": "tt001"})
        self.assertEqual(len(item["assets"]), 2)
        self.assertEqual(item["progress"]["playcount"], 1)
        self.assertEqual(item["progress"]["position"], 731)
        self.assertEqual(
            set(self.catalog.state["torrents"]["fixture"]["file_keys"].values()), {key}
        )
        self.assertEqual(
            self.media._identity.canonical_key(self.catalog.state["items"], first_key),
            key,
        )
        self.assertEqual(
            self.media._identity.canonical_key(self.catalog.state["items"], second_key),
            key,
        )
        self.assertTrue(
            any(args["movieid"] == 1 and args["playcount"] == 1 for _, args in writes)
        )

    def test_alias_merge_keeps_newer_explicit_reset_and_archives_prior_progress(
        self,
    ) -> None:
        items = {
            "movie:tmdb:10": {
                "content_key": "movie:tmdb:10",
                "media_type": "movies",
                "title": "Feature",
                "year": 2000,
                "provider_ids": {"tmdb": "10"},
                "assets": {},
                "progress": {
                    "playcount": 0,
                    "position": 0,
                    "total": 0,
                    "lastplayed": 0,
                },
                "native_edit_at": 300,
            },
            "movie:imdb:tt001": {
                "content_key": "movie:imdb:tt001",
                "media_type": "movies",
                "title": "Translated",
                "year": 2000,
                "provider_ids": {"imdb": "tt001"},
                "assets": {},
                "progress": {
                    "playcount": 1,
                    "position": 731,
                    "total": 2400,
                    "lastplayed": 200,
                },
            },
        }
        metadata = {
            **items["movie:tmdb:10"],
            "provider_ids": {"tmdb": "10", "imdb": "tt001"},
        }
        resolved = self.media._identity.resolve_identity(metadata, items)
        self.assertEqual(len(items), 1)
        item = items[resolved["content_key"]]
        self.assertEqual(item["progress"]["playcount"], 0)
        self.assertEqual(item["progress"]["position"], 0)
        self.assertEqual(item["native_edit_at"], 300)
        self.assertEqual(
            item["merged_histories"]["movie:imdb:tt001"]["progress"]["position"], 731
        )

    def test_ambiguous_providerless_fallback_does_not_choose_a_provider_by_order(
        self,
    ) -> None:
        items = {}
        for provider in ("10", "20"):
            key = "movie:tmdb:" + provider
            items[key] = {
                "content_key": key,
                "media_type": "movies",
                "title": "Feature",
                "year": 2000,
                "provider_ids": {"tmdb": provider},
                "assets": {},
                "progress": {"playcount": 1},
            }
        metadata = {
            "content_key": "movie:title:feature:year:2000",
            "media_type": "movies",
            "title": "Feature",
            "year": 2000,
            "provider_ids": {},
        }
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                ordered = dict(reversed(list(items.items()))) if reverse else items
                resolved = self.media._identity.resolve_identity(
                    metadata, copy.deepcopy(ordered)
                )
                self.assertEqual(resolved["content_key"], metadata["content_key"])
                self.assertEqual(resolved["provider_ids"], {})

    def test_provider_bridge_with_conflicting_shared_ids_keeps_records_separate(
        self,
    ) -> None:
        items = {
            "movie:tmdb:10": {
                "content_key": "movie:tmdb:10",
                "media_type": "movies",
                "title": "Feature",
                "year": 2000,
                "provider_ids": {"tmdb": "10"},
                "assets": {},
                "progress": {},
            },
            "movie:tmdb:20": {
                "content_key": "movie:tmdb:20",
                "media_type": "movies",
                "title": "Feature",
                "year": 2000,
                "provider_ids": {"tmdb": "20", "imdb": "tt001"},
                "assets": {},
                "progress": {"playcount": 1},
            },
        }
        metadata = {
            **items["movie:tmdb:10"],
            "provider_ids": {"tmdb": "10", "imdb": "tt001"},
        }
        resolved = self.media._identity.resolve_identity(metadata, items)
        self.assertEqual(resolved["content_key"], "movie:tmdb:10")
        self.assertEqual(len(items), 2)
        self.assertEqual(items["movie:tmdb:20"]["progress"]["playcount"], 1)

    def test_native_reacquisition_does_not_restore_replaced_torrent_bytes(self) -> None:
        path = str(self.base / "replaced.mkv")
        asset = {
            "source_path": path,
            "library_path": path,
            "superseded_by": "other",
            "superseded_asset_id": "new-torrent:0",
            "available": False,
        }
        items = {"original": {"assets": {"old-torrent:0": asset}}}
        self.media._identity.reconcile_native_path(items, path, "original")
        self.assertNotIn("superseded_by", asset)
        self.assertEqual(asset["superseded_asset_id"], "new-torrent:0")
        self.assertFalse(self.media._identity.asset_claims_path(asset, path))

    def test_explicit_progress_reset_clears_serialized_nfo_timestamp(self) -> None:
        source = self.base / "Feature.2000.mkv"
        source.write_bytes(b"fixture video")
        self.catalog.add_local([source], "movies")
        selected = self.catalog.select("movies")
        key = selected["content_key"]
        self.catalog.progress(
            key, position=731, total=2400, playcount=1, now=1767268800
        )
        sidecar = Path(selected["library_path"]).with_suffix(".nfo")
        self.assertTrue(
            self.media.parse_nfo(sidecar.read_bytes()).findtext("lastplayed")
        )
        self.catalog.update_progress(
            key, {"position": 0, "total": 0, "playcount": 0, "lastplayed": 0}
        )
        root = self.media.parse_nfo(sidecar.read_bytes())
        self.assertEqual(root.findtext("playcount"), "0")
        self.assertFalse(root.findtext("lastplayed"))
        rows = {
            "movies": [
                self.movie(
                    str(source),
                    title="Feature",
                    playcount=0,
                    lastplayed=root.findtext("lastplayed") or "",
                    resume={"position": 0, "total": 0},
                )
            ]
        }
        controller, _writes = self.controller(rows)
        controller.import_library(restore=True)
        self.assertEqual(self.catalog.state["items"][key]["progress"]["lastplayed"], 0)

    def test_season_range_folder_uses_numbered_filenames_without_collapsing_history(
        self,
    ) -> None:
        """A season pack has one independent content identity per numbered file."""
        digest = "a" * 40
        name = "Show.S01E01-E12"
        torrent = {
            "id": 7,
            "_daemon_epoch": EPOCH,
            "_rpc_session": "fixture-session",
            "hashString": digest,
            "name": name,
            "downloadDir": str(self.base / "downloads"),
            "files": [
                {
                    "name": f"{name}/{number:02d}.mkv",
                    "length": 1024,
                    "bytesCompleted": 0,
                }
                for number in (1, 2, 12)
            ],
            "fileStats": [{"wanted": True, "bytesCompleted": 0} for _ in range(3)],
            "status": 4,
            "addedDate": 10,
        }
        self.catalog.register_source(
            {
                "hash": digest,
                "media_type": "series",
                "managed_queue": True,
                "creation_instance": {"id": torrent["id"], "daemon_epoch": EPOCH},
            }
        )
        self.catalog.ingest([torrent], now=100)
        items = self.catalog.state["items"]
        self.assertEqual(len(items), 3)
        self.assertEqual(
            {(item["season"], item["episode"]) for item in items.values()},
            {(1, 1), (1, 2), (1, 12)},
        )
        self.assertEqual(
            self.catalog.queue_plan(torrent, free_bytes=10**9)["status"], "plan"
        )
        self.assertIsNone(self.media._episode(f"{name}/Pilot.mkv", name))
        self.assertEqual(self.media._episode("Show.S01E05/01.mkv", "Show"), (1, 5))
        self.assertIsNone(self.media._episode("Show.S01E01-S02E12/01.mkv", "Show"))
        self.assertEqual(self.media._episode(f"{name}/Show.S01E02.mkv", name), (1, 2))

    def test_native_episode_numbering_clears_and_durably_preserves_ambiguity(
        self,
    ) -> None:
        """Native numbering survives refresh of the same unnumbered local asset."""
        path = self.base / "Show" / "Pilot.mkv"
        path.parent.mkdir()
        path.write_bytes(b"completed local episode")
        self.catalog.add_local([path], "series")
        selected = self.catalog.select_manual_file(path)
        key = selected["content_key"]
        item = self.catalog.state["items"][key]
        self.assertTrue(item["ambiguous"])
        rows = {
            "episodes": [
                {
                    "episodeid": 4,
                    "file": selected["library_path"],
                    "title": "Pilot",
                    "season": 1,
                    "episode": 1,
                    "showtitle": item["show_title"],
                    "playcount": 0,
                    "lastplayed": "",
                    "resume": {"position": 17, "total": 1200},
                }
            ]
        }
        controller, writes = self.controller(rows)
        controller.import_library(restore=False)
        self.assertFalse(self.catalog.state["items"][key].get("ambiguous"))
        self.assertEqual(self.catalog.select("series")["content_key"], key)
        self.catalog.add_local([path], "series")
        continued = self.catalog.select("series")
        self.assertEqual(continued["content_key"], key)
        self.assertEqual((continued["season"], continued["episode"]), (1, 1))
        self.assertEqual(continued["resume"]["position"], 17)
        self.assertEqual(writes, [])
        # An unrelated replacement torrent cannot inherit this native evidence.
        replacement_hash = "b" * 40
        self.catalog.register_source({"hash": replacement_hash, "media_type": "series"})
        replacement = {
            "id": 8,
            "hashString": replacement_hash,
            "name": "Show",
            "downloadDir": str(path.parent),
            "files": [
                {
                    "name": path.name,
                    "length": path.stat().st_size,
                    "bytesCompleted": path.stat().st_size,
                }
            ],
            "fileStats": [{"wanted": True, "bytesCompleted": path.stat().st_size}],
            "status": 6,
            "addedDate": 20,
        }
        self.catalog.ingest([replacement], now=200)
        replacement_key = self.catalog.state["torrents"][replacement_hash]["file_keys"][
            "0"
        ]
        self.assertNotEqual(replacement_key, key)
        self.assertTrue(self.catalog.state["items"][replacement_key]["ambiguous"])

    def test_providerless_fallback_does_not_join_disjoint_provider_records(
        self,
    ) -> None:
        """Equal title/year does not prove two independent provider records agree."""
        items = {}
        for provider, value, position in (("tmdb", "10", 731), ("imdb", "tt20", 100)):
            key = f"movie:{provider}:{value}"
            items[key] = {
                "content_key": key,
                "media_type": "movies",
                "title": "Feature",
                "year": 2000,
                "provider_ids": {provider: value},
                "assets": {provider: {"source_path": f"/missing/{provider}.mkv"}},
                "progress": {"playcount": 1, "position": position},
            }
        metadata = {
            "content_key": "movie:title:feature:year:2000",
            "media_type": "movies",
            "title": "Feature",
            "year": 2000,
            "provider_ids": {},
        }
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                ordered = dict(reversed(list(items.items()))) if reverse else items
                state = copy.deepcopy(ordered)
                resolved = self.media._identity.resolve_identity(metadata, state)
                self.assertEqual(resolved["content_key"], metadata["content_key"])
                self.assertEqual(resolved["provider_ids"], {})
                self.assertEqual(state, ordered)

    def test_native_rewatch_after_reset_accepts_the_same_empty_timestamp(self) -> None:
        """A later edit from the reset-owning native row cannot be restored away."""
        native = self.movie(
            "/missing/Native.2000.mkv",
            lastplayed="",
            playcount=1,
            resume={"position": 0, "total": 2400},
        )
        rows = {"movies": [native]}
        controller, writes = self.controller(rows)
        controller.import_library(restore=False)
        key = self.catalog.find_path(native["file"])
        self.assertEqual(self.catalog.state["items"][key]["progress"]["playcount"], 1)
        for count in (0, 1):
            native["playcount"] = count
            controller.import_library(restore=False)
            controller.import_library(restore=True)
            self.assertEqual(
                self.catalog.state["items"][key]["progress"]["playcount"], count
            )
        self.assertEqual(writes, [])

    def test_direct_file_resume_edits_survive_enumeration_and_catalog_reload(
        self,
    ) -> None:
        """A direct-file observation records both forward and backward seek edits."""
        row = {
            "file": "/missing/Direct.Movie.mkv",
            "playcount": 0,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 731, "total": 2400},
        }
        controller, writes = self.controller({})
        controller.import_file_history([row])
        key = self.catalog.find_path(row["file"])
        self.assertEqual(self.catalog.state["items"][key]["progress"]["position"], 731)
        controller.import_library(restore=False)
        self.catalog = self.media.MediaCatalog(
            self.base / f"state-{self.counter}",
            self.base / f"library-{self.counter}",
            self.base / "torrents",
            minimum_size=1,
        )
        self.assertIn(key, self.catalog.state["items"])
        self.assertEqual(self.catalog.state["items"][key]["progress"]["position"], 731)
        controller, writes = self.controller({})
        for position in (1000, 100):
            row["resume"]["position"] = position
            controller.import_file_history([row])
            self.assertEqual(
                self.catalog.state["items"][key]["progress"]["position"], position
            )
        self.assertEqual(writes, [])

    def test_import_before_stop_keeps_replacement_progress_out_of_active_history(
        self,
    ) -> None:
        for replacement_count in (0, 3):
            with self.subTest(replacement_count=replacement_count):
                self.assert_imported_replacement_keeps_active_history(replacement_count)

    def assert_imported_replacement_keeps_active_history(
        self, replacement_count: int
    ) -> None:
        self.new_catalog()
        original = self.movie(
            "/missing/active-reused.mkv",
            uniqueid={"imdb": "tt1000001"},
            playcount=0,
            lastplayed="",
        )
        rows = {"movies": [original]}
        controller, writes = self.controller(rows)
        self.addCleanup(controller.close)
        controller.import_library()
        key = self.catalog.find_path(original["file"])
        progress = copy.deepcopy(self.catalog.state["items"][key]["progress"])
        controller.active = {
            "key": key,
            "file": original["file"],
            "position": 731,
            "total": 2400,
            "playcount": 0,
        }
        replacement = self.movie(
            original["file"],
            movieid=2,
            title="Replacement Movie",
            uniqueid={"imdb": "tt1000002"},
            playcount=replacement_count,
            lastplayed="",
            resume={"position": 0, "total": 2400},
        )
        rows["movies"] = [replacement]
        delegate = controller.rpc
        samples = []

        def rpc(method: str, arguments: JsonObject) -> Any:
            if method == "Player.GetActivePlayers":
                return []
            if method == "Files.GetFileDetails":
                samples.append(arguments["file"])
                return {"filedetails": copy.deepcopy(replacement)}
            return delegate(method, arguments)

        controller.rpc = rpc
        self.assertTrue(controller._poll_library(imported=False, due=False))
        self.assertNotEqual(self.catalog.find_path(original["file"]), key)
        self.assertEqual(self.catalog.state["items"][key]["progress"], progress)
        self.assertIsNone(controller.active)
        self.assertEqual(samples, [])
        self.assertEqual(writes, [])

    def test_final_sample_rechecks_identity_after_native_reply(self) -> None:
        original = self.movie(
            "/missing/final-sample-race.mkv",
            uniqueid={"imdb": "tt2000001"},
            playcount=0,
            lastplayed="",
        )
        rows = {"movies": [original]}
        controller, writes = self.controller(rows)
        self.addCleanup(controller.close)
        controller.import_library()
        key = self.catalog.find_path(original["file"])
        progress = copy.deepcopy(self.catalog.state["items"][key]["progress"])
        controller.active = {
            "key": key,
            "file": original["file"],
            "position": 731,
            "total": 2400,
            "playcount": 0,
        }
        replacement = self.movie(
            original["file"],
            movieid=2,
            title="Replacement Movie",
            uniqueid={"imdb": "tt2000002"},
            playcount=3,
            lastplayed="",
            resume={"position": 0, "total": 2400},
        )
        delegate = controller.rpc
        samples = []

        def rpc(method: str, arguments: JsonObject) -> Any:
            if method == "Player.GetActivePlayers":
                return []
            if method == "Files.GetFileDetails":
                samples.append(arguments["file"])
                rows["movies"] = [replacement]
                controller.import_library()
                return {"filedetails": copy.deepcopy(replacement)}
            return delegate(method, arguments)

        controller.rpc = rpc
        controller.capture()
        self.assertNotEqual(self.catalog.find_path(original["file"]), key)
        self.assertEqual(self.catalog.state["items"][key]["progress"], progress)
        self.assertIsNone(controller.active)
        self.assertEqual(samples, [original["file"]])
        self.assertEqual(writes, [])


if __name__ == "__main__":
    unittest.main()
