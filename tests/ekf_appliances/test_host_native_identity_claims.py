"""Bind native alias admission to exact observations and frozen source evidence."""

# Keep unittest assertions and nonpackage discovery consistent with the support fixture.
# ruff: noqa: PT009, INP001
from __future__ import annotations

import copy
import runpy
import types
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

_support = types.SimpleNamespace(
    **runpy.run_path(
        str(Path(__file__).with_name("test_host_media_asset_ownership.py"))
    )
)
FIRST = "a" * 40
SECOND = "b" * 40


class NativeIdentityClaimTests(unittest.TestCase):
    """Compose the existing private fixture without discovering its old tests again."""

    @classmethod
    def setUpClass(cls) -> None:
        """Load the same explicit sibling media implementation used by the support."""
        _support.NativeReconciliationBoundaryTests.setUpClass()

    def _new_case(self) -> Any:
        """Own setup and cleanup while leaving the support's test method uncalled."""
        case = _support.NativeReconciliationBoundaryTests(
            "test_only_approved_alias_enriches_established_show"
        )
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    @staticmethod
    def _shows() -> list[dict[str, Any]]:
        """Supply a retained anchor and two competing supplemental provider IDs."""
        return [
            {"tvshowid": 10, "title": "Show", "uniqueid": {"tvdb": "10"}},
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

    def _seed(self, case: Any) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        """Establish ordinary numbering, provider identity and independent progress."""
        source, torrent, seed = case._numbered_alias_fixture()
        seed["tvshowid"] = 10
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [seed]}, accepted=1
        )
        self.assertEqual(
            case.media._identity.show_ids(case.rows(torrent)[0]), {"tvdb": "10"}
        )
        return source, torrent, seed

    def _observations(
        self, case: Any, source: Path, *, same_path: bool
    ) -> tuple[dict, dict]:
        """Keep chronology distinct while varying only the alias pathname sharing."""
        alias, losing = case._projection_alias(source)
        losing["tvshowid"] = 61
        winner_path = alias
        if not same_path:
            winner_path = alias.with_name("Show.S01E01-E04.mkv")
            winner_path.symlink_to(source)
        winning = copy.deepcopy(losing)
        winning.update(
            episodeid=64,
            tvshowid=62,
            file=str(winner_path),
            lastplayed="2026-01-03 12:00:00",
        )
        winning["resume"]["position"] = 456
        return losing, winning

    @staticmethod
    def _history_state(case: Any) -> dict[str, Any]:
        """Ignore only the normal batch pruning of obsolete native row IDs."""
        result = copy.deepcopy(case.catalog.state["items"])
        for item in result.values():
            item.pop("native_observations", None)
        return result

    def _assert_winner(
        self, case: Any, torrent: dict, source: Path, winning: dict
    ) -> str:
        """Require the winning provider, history, mapping and accepted alias receipt."""
        item = case.rows(torrent)[0]
        key = item["content_key"]
        self.assertTrue(item["ambiguous"])
        self.assertEqual((item["season"], item["episode"]), (None, None))
        self.assertEqual(
            case.media._identity.show_ids(item), {"tvdb": "10", "imdb": "ttB"}
        )
        self.assertEqual(
            item["progress"],
            {
                **winning["resume"],
                "playcount": winning["playcount"],
                "lastplayed": case.media._played_at(winning["lastplayed"]),
            },
        )
        self.assertEqual(case.catalog.state["torrents"][FIRST]["file_keys"], {"0": key})
        self.assertEqual(case.catalog.find_path(source), key)
        self.assertTrue(
            any(
                asset.get("library_path") == winning["file"]
                and asset.get("native_label_binding")
                for asset in item["assets"].values()
            )
        )
        self.assertFalse(
            any(
                case.media._identity.show_ids(row).get("imdb") == "ttA"
                for row in case.catalog.state["items"].values()
            )
        )
        return key

    def test_same_alias_path_admits_only_the_winning_observation(self) -> None:
        """An approved pathname cannot admit the older row's different show ID."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case = self._new_case()
                source, torrent, _seed = self._seed(case)
                losing, winning = self._observations(case, source, same_path=True)
                self.assertEqual(losing["file"], winning["file"])
                rows = [winning, losing] if reverse else [losing, winning]
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": rows}, accepted=1
                )
                key = self._assert_winner(case, torrent, source, winning)
                case._reload()
                self.assertEqual(
                    self._assert_winner(case, torrent, source, winning), key
                )
                observations = case.catalog.state["items"][key].get(
                    "native_observations", {}
                )
                self.assertIn("series:64", observations)
                self.assertNotIn("series:63", observations)

    def test_rejected_identity_stays_rejected_after_reimport_and_reload(self) -> None:
        """Persisted source evidence survives a later batch and native reindexing."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case = self._new_case()
                source, torrent, _seed = self._seed(case)
                losing, winning = self._observations(case, source, same_path=False)
                rows = [winning, losing] if reverse else [losing, winning]
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": rows}, accepted=1
                )
                key = self._assert_winner(case, torrent, source, winning)
                before = self._history_state(case)
                for native_id in (65, 66):
                    case._reload()
                    losing["episodeid"] = native_id
                    case._import_alias_case(
                        {"tvshows": self._shows(), "episodes": [losing]}, accepted=0
                    )
                    self.assertEqual(self._history_state(case), before)
                    self.assertEqual(
                        self._assert_winner(case, torrent, source, winning), key
                    )
                    case._assert_projection_alias_unpublished(Path(losing["file"]))
                winning.update(episodeid=67, lastplayed="2026-01-04 12:00:00")
                winning["resume"]["position"] = 600
                current_rows = [winning, losing] if reverse else [losing, winning]
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": current_rows}, accepted=1
                )
                self.assertEqual(
                    self._assert_winner(case, torrent, source, winning), key
                )
                case._assert_projection_alias_unpublished(Path(losing["file"]))
                self.assertIn(
                    "series:67", case.catalog.state["items"][key]["native_observations"]
                )

    def test_equal_freshness_conflicting_aliases_preserve_numbered_owner(self) -> None:
        """Equal-rank conflicting labels cannot select an identity by row order."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case = self._new_case()
                source, torrent, seed = self._seed(case)
                first, second = self._observations(case, source, same_path=False)
                first["lastplayed"] = second["lastplayed"]
                first["resume"] = copy.deepcopy(second["resume"])
                before = self._history_state(case)
                rows = [second, first] if reverse else [first, second]
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": rows}, accepted=0
                )
                self.assertEqual(self._history_state(case), before)
                case._reload()
                self.assertEqual(self._history_state(case), before)
                case._assert_ordinary_alias_owner(torrent, source, {"tvdb": "10"}, seed)
                for row in rows:
                    case._assert_projection_alias_unpublished(Path(row["file"]))

    def test_symlinked_download_directory_retains_lexical_provenance(self) -> None:
        """A fixed canonical target admits a legitimate alias under a lexical root."""
        case = self._new_case()
        physical = case.root / "physical-downloads"
        case.download.rename(physical)
        case.download.symlink_to(physical, target_is_directory=True)
        source, torrent, _seed = self._seed(case)
        alias, observed = case._projection_alias(source)
        observed["tvshowid"] = 10
        self.assertNotEqual(str(source), str(source.resolve()))
        self.assertEqual(alias.resolve(), physical / source.name)
        planner = case.media._identity.prepare_native_label_plans

        def inspect_plan(
            state: dict, rows: list, batch: dict, torrents: Any, services: dict
        ) -> None:
            planner(state, rows, batch, torrents, services)
            plan = batch["plans"][str(source)]
            self.assertEqual(plan["source"], str(source))
            self.assertEqual(plan["canonical_source"], str(physical / source.name))

        with patch.object(
            case.media._identity, "prepare_native_label_plans", side_effect=inspect_plan
        ):
            case._import_alias_case(
                {"tvshows": self._shows(), "episodes": [observed]}, accepted=1
            )
        item = case.rows(torrent)[0]
        key = item["content_key"]
        self.assertTrue(item["ambiguous"])
        self.assertEqual(item["assets"][FIRST + ":0"]["source_path"], str(source))
        self.assertEqual(torrent["downloadDir"], str(case.download))
        self.assertEqual(item["progress"]["position"], observed["resume"]["position"])
        self.assertEqual(case.media._identity.show_ids(item), {"tvdb": "10"})
        self.assertEqual(case.catalog.find_path(source), key)
        case._reload()
        self.assertEqual(case.rows(torrent)[0]["content_key"], key)
        self.assertEqual(
            case.rows(torrent)[0]["assets"][FIRST + ":0"]["source_path"], str(source)
        )

    def test_retarget_after_early_guard_cannot_import_into_the_new_target(self) -> None:
        """Changing the alias during later resolution preserves both source histories."""
        case = self._new_case()
        source, first, seed = self._seed(case)
        second = case.torrent(SECOND, "Show", ["Show.S01E02.mkv"])
        case._migration_instance(second, 8)
        self.assertEqual(case.catalog.ingest([first, second], now=101)["errors"], [])
        other = case.download / "Show.S01E02.mkv"
        other_row = case._migration_episode(other, "Show", native_id=61, position=222)
        other_row.update(
            season=1, episode=2, tvshowid=10, lastplayed="2026-01-01 12:00:00"
        )
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [seed, other_row]}, accepted=2
        )
        alias, observed = case._projection_alias(source)
        observed["tvshowid"] = 10
        before = self._history_state(case)
        mappings = {
            digest: copy.deepcopy(case.catalog.state["torrents"][digest]["file_keys"])
            for digest in (FIRST, SECOND)
        }
        identity = case.media._identity
        resolve_source = identity.native_path_source
        guard = identity._guard_planned_native_alias
        with patch.object(
            identity, "_guard_planned_native_alias", wraps=guard
        ) as checked:

            def retarget(items: dict, file: str) -> str:
                self.assertGreater(checked.call_count, 0)
                self.assertEqual(str(file), str(alias))
                self.assertEqual(alias.resolve(), source.resolve())
                alias.unlink()
                alias.symlink_to(other)
                return resolve_source(items, file)

            with patch.object(
                identity, "native_path_source", side_effect=retarget
            ) as intercepted:
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": [observed]}, accepted=0
                )
        intercepted.assert_called_once()
        self.assertEqual(alias.resolve(), other.resolve())
        self.assertEqual(self._history_state(case), before)
        case._reload()
        self.assertEqual(self._history_state(case), before)
        for digest, path in ((FIRST, source), (SECOND, other)):
            key = mappings[digest]["0"]
            self.assertEqual(
                case.catalog.state["torrents"][digest]["file_keys"], mappings[digest]
            )
            self.assertEqual(case.catalog.find_path(path), key)
            self.assertEqual(
                case.catalog.select("series", torrent_hash=digest, root=path)[
                    "content_key"
                ],
                key,
            )
        case._assert_projection_alias_unpublished(alias)

    def test_conflicting_alias_excluded_by_identity_cannot_bypass_quarantine(
        self,
    ) -> None:
        """Admit the anchored show while refusing its incompatible same-source alias."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case = self._new_case()
                source, torrent, _seed = self._seed(case)
                first, second = self._observations(case, source, same_path=False)
                first["tvshowid"] = 10
                second["tvshowid"] = 20
                shows = [
                    *self._shows(),
                    {"tvshowid": 20, "title": "Show", "uniqueid": {"tvdb": "20"}},
                ]
                rows = [second, first] if reverse else [first, second]
                case._import_alias_case(
                    {"tvshows": shows, "episodes": rows}, accepted=1
                )
                key = case.rows(torrent)[0]["content_key"]
                for reloaded in (False, True):
                    if reloaded:
                        case._reload()
                    item = case.rows(torrent)[0]
                    self.assertEqual(item["content_key"], key)
                    self.assertTrue(item["ambiguous"])
                    self.assertEqual(
                        case.media._identity.show_ids(item), {"tvdb": "10"}
                    )
                    self.assertEqual(
                        item["progress"],
                        {
                            **first["resume"],
                            "playcount": first["playcount"],
                            "lastplayed": case.media._played_at(first["lastplayed"]),
                        },
                    )
                    self.assertEqual(
                        case.catalog.state["torrents"][FIRST]["file_keys"], {"0": key}
                    )
                    self.assertEqual(case.catalog.find_path(source), key)
                    self.assertFalse(
                        any(
                            case.media._identity.show_ids(row).get("tvdb") == "20"
                            for row in case.catalog.state["items"].values()
                        )
                    )
                    case._assert_projection_alias_unpublished(Path(second["file"]))

    def test_explicit_reset_winner_excludes_equal_time_nonreset_identity(self) -> None:
        """The unchanged reset-first rank must decide which identities can compete."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case = self._new_case()
                source, torrent, _seed = self._seed(case)
                losing, winning = self._observations(case, source, same_path=False)
                losing["lastplayed"] = winning["lastplayed"]
                winning["_native_history_reset"] = True
                winning["resume"]["position"] = 0
                winning["playcount"] = 0
                rows = [winning, losing] if reverse else [losing, winning]
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": rows}, accepted=1
                )
                key = self._assert_winner(case, torrent, source, winning)
                item = case.catalog.state["items"][key]
                self.assertGreater(item["native_edit_at"], 0)
                self.assertEqual(item["progress"]["position"], 0)
                self.assertEqual(item["progress"]["playcount"], 0)
                case._assert_projection_alias_unpublished(Path(losing["file"]))
                case._reload()
                self.assertEqual(
                    self._assert_winner(case, torrent, source, winning), key
                )
