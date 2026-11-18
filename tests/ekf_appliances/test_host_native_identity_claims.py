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

    def _assert_anchored_combined_owner(
        self, case: Any, torrent: dict, source: Path, observed: dict
    ) -> str:
        """Require the admitted show and full progress to own the physical source."""
        item = case.rows(torrent)[0]
        key = item["content_key"]
        self.assertTrue(item["ambiguous"])
        self.assertEqual((item["season"], item["episode"]), (None, None))
        self.assertEqual(case.media._identity.show_ids(item), {"tvdb": "10"})
        self.assertEqual(
            item["progress"],
            {
                **observed["resume"],
                "playcount": observed["playcount"],
                "lastplayed": case.media._played_at(observed["lastplayed"]),
            },
        )
        self.assertEqual(case.catalog.find_path(source), key)
        self.assertEqual(case.catalog.state["torrents"][FIRST]["file_keys"], {"0": key})
        self.assertEqual(item["assets"][FIRST + ":0"]["source_path"], str(source))
        self.assertTrue(
            any(
                asset.get("library_path") == observed["file"]
                and asset.get("native_label_binding")
                for asset in item["assets"].values()
            )
        )
        return key

    def test_refused_raw_claim_cannot_borrow_approved_alias_evidence(self) -> None:
        """Refuse an incompatible raw observation before it can promote the alias."""
        cases = ((False, False), (False, True), (True, False), (True, True))
        for ordinary_alias, reverse in cases:
            with self.subTest(ordinary_alias=ordinary_alias, reverse=reverse):
                case = self._new_case()
                source, torrent, seed = self._seed(case)
                _alias, admitted = case._projection_alias(source)
                admitted.update(tvshowid=10, lastplayed="2026-01-03 12:00:00")
                refused_path = source
                if ordinary_alias:
                    refused_path = Path(admitted["file"]).with_name(source.name)
                    refused_path.symlink_to(source)
                refused = copy.deepcopy(seed)
                refused.update(
                    file=str(refused_path),
                    episodeid=64,
                    tvshowid=20,
                    lastplayed="2026-01-04 12:00:00",
                )
                refused["resume"]["position"] = 700
                shows = [
                    *self._shows(),
                    {"tvshowid": 20, "title": "Show", "uniqueid": {"tvdb": "20"}},
                ]
                rows = [admitted, refused] if reverse else [refused, admitted]
                case._import_alias_case(
                    {"tvshows": shows, "episodes": rows}, accepted=1
                )
                key = self._assert_anchored_combined_owner(
                    case, torrent, source, admitted
                )
                self.assertFalse(
                    any(
                        case.media._identity.show_ids(item).get("tvdb") == "20"
                        for item in case.catalog.state["items"].values()
                    )
                )
                self.assertFalse(
                    any(
                        "series:64" in item.get("native_observations", {})
                        for item in case.catalog.state["items"].values()
                    )
                )
                before = self._history_state(case)
                case._reload()
                self.assertEqual(self._history_state(case), before)
                self.assertEqual(
                    self._assert_anchored_combined_owner(
                        case, torrent, source, admitted
                    ),
                    key,
                )

    def test_broken_new_alias_preserves_numbered_identity_and_history(self) -> None:
        """Import stale history without promoting a missing target's new label."""
        case = self._new_case()
        source, torrent, seed = self._seed(case)
        seed.update(episodeid=69, lastplayed="2026-01-02 12:00:00")
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [seed]}, accepted=1
        )
        alias, stale = case._projection_alias(source)
        stale.update(tvshowid=10, lastplayed="2026-01-01 12:00:00")
        key = case.rows(torrent)[0]["content_key"]
        self.assertEqual(case.rows(torrent)[0].get("native_edit_at", 0), 0)
        before = self._history_state(case)
        mapping = copy.deepcopy(case.catalog.state["torrents"][FIRST]["file_keys"])
        source.unlink()
        self.assertTrue(alias.is_symlink())
        self.assertFalse(alias.exists())
        self.assertFalse(source.exists())
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [stale]}, accepted=1
        )
        self.assertEqual(self._history_state(case), before)
        item = case.rows(torrent)[0]
        self.assertFalse(item["ambiguous"])
        self.assertEqual((item["season"], item["episode"]), (1, 1))
        self.assertEqual(case.media._identity.show_ids(item), {"tvdb": "10"})
        self.assertEqual(case.catalog.state["torrents"][FIRST]["file_keys"], mapping)
        self.assertEqual(case.catalog.find_path(source), key)
        case._assert_projection_alias_unpublished(alias)
        case._reload()
        self.assertEqual(self._history_state(case), before)
        self.assertEqual(case.catalog.state["torrents"][FIRST]["file_keys"], mapping)
        self.assertEqual(case.catalog.find_path(source), key)
        self.assertEqual(
            case.media._identity.show_ids(case.rows(torrent)[0]), {"tvdb": "10"}
        )
        case._assert_projection_alias_unpublished(alias)

    def test_retained_observation_cannot_hide_equal_rank_identity_conflict(
        self,
    ) -> None:
        """Arbitrate equal-time identities independently of sequential edit state."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case = self._new_case()
                source, torrent, seed = self._seed(case)
                seed.update(episodeid=68, lastplayed="2026-01-03 12:00:00")
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": [seed]}, accepted=1
                )
                first, second = self._observations(case, source, same_path=False)
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": [first]}, accepted=1
                )
                item = case.rows(torrent)[0]
                self.assertEqual(item.get("native_edit_at", 0), 0)
                self.assertEqual(
                    item["native_observations"]["series:63"]["progress"]["lastplayed"],
                    case.media._played_at("2026-01-02 12:00:00"),
                )
                case._assert_ordinary_alias_owner(torrent, source, {"tvdb": "10"}, seed)
                for row in (first, second):
                    row["lastplayed"] = "2026-01-04 12:00:00"
                    row["resume"]["position"] = 456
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

    def test_same_progress_receipt_cannot_admit_conflicting_show_ids(self) -> None:
        """Require compatible identity even when an exact accepted label continues."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case = self._new_case()
                source, torrent, _seed = self._seed(case)
                alias, accepted = case._projection_alias(source)
                accepted["tvshowid"] = 10
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": [accepted]}, accepted=1
                )
                key = self._assert_anchored_combined_owner(
                    case, torrent, source, accepted
                )
                first, second = copy.deepcopy(accepted), copy.deepcopy(accepted)
                first["tvshowid"] = 61
                second.update(tvshowid=62, episodeid=64)
                self.assertEqual(first["file"], second["file"])
                self.assertEqual(first["resume"], second["resume"])
                self.assertEqual(first["lastplayed"], second["lastplayed"])
                before = self._history_state(case)
                rows = [second, first] if reverse else [first, second]
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": rows}, accepted=0
                )
                self.assertEqual(self._history_state(case), before)
                self.assertEqual(case.catalog.find_path(alias), key)
                case._reload()
                self.assertEqual(self._history_state(case), before)
                self.assertEqual(
                    self._assert_anchored_combined_owner(
                        case, torrent, source, accepted
                    ),
                    key,
                )

    def test_deleted_registered_alias_keeps_newer_history_and_restoration(self) -> None:
        """Keep a missing registered label's source identity and saved progress."""
        case = self._new_case()
        source, torrent, _seed = self._seed(case)
        alias, accepted = case._projection_alias(source)
        accepted["tvshowid"] = 10
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [accepted]}, accepted=1
        )
        key = self._assert_anchored_combined_owner(case, torrent, source, accepted)
        other_history = self._history_state(case)
        other_history.pop(key)
        alias.unlink()
        self.assertTrue(source.is_file())
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())
        case._reload()
        self.assertEqual(case.catalog.native_path_owner(alias), (key, False))
        newer = copy.deepcopy(accepted)
        newer.update(episodeid=70, playcount=1, lastplayed="2026-01-03 12:00:00")
        newer["resume"]["position"] = 456
        self.assertEqual(
            case._import_migration_rows(
                {"tvshows": self._shows(), "episodes": [newer]}
            ),
            [],
        )
        self.assertEqual(
            self._assert_anchored_combined_owner(case, torrent, source, newer), key
        )
        before_restore = self._history_state(case)
        stale = copy.deepcopy(accepted)
        stale.update(episodeid=71)
        self.assertEqual(
            case._import_migration_rows(
                {"tvshows": self._shows(), "episodes": [stale]}
            ),
            [
                (
                    "VideoLibrary.SetEpisodeDetails",
                    {
                        "episodeid": 71,
                        "playcount": newer["playcount"],
                        "resume": newer["resume"],
                        "lastplayed": newer["lastplayed"],
                    },
                )
            ],
        )
        self.assertEqual(self._history_state(case), before_restore)
        saved = {
            "file": str(alias),
            "playcount": 2,
            "lastplayed": "2026-01-04 12:00:00",
            "resume": {"position": 813, "total": 2400},
        }
        controller, writes = case._controller({})
        try:
            result = controller.import_file_history([saved])
        finally:
            controller.close()
        self.assertEqual(result, {"files": 1, "watched": 1, "resume": 1})
        self.assertEqual(writes, [])
        self.assertEqual(
            self._assert_anchored_combined_owner(case, torrent, source, saved), key
        )
        retained = self._history_state(case)
        retained.pop(key)
        self.assertEqual(retained, other_history)
        all_items = copy.deepcopy(case.catalog.state["items"])
        case._reload()
        self.assertEqual(case.catalog.state["items"], all_items)
        self.assertEqual(
            self._assert_anchored_combined_owner(case, torrent, source, saved), key
        )
        self.assertEqual(case.catalog.native_path_owner(alias), (key, False))
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())
        self.assertTrue(source.is_file())

    def test_older_raw_supplement_cannot_poison_the_winning_alias(self) -> None:
        """Refuse stale supplemental IDs before they can claim an approved label."""
        cases = ((False, False), (False, True), (True, False), (True, True))
        for ordinary_alias, reverse in cases:
            with self.subTest(ordinary_alias=ordinary_alias, reverse=reverse):
                case = self._new_case()
                source, torrent, seed = self._seed(case)
                alias, winning = case._projection_alias(source)
                winning.update(
                    episodeid=71, tvshowid=62, lastplayed="2026-01-03 12:00:00"
                )
                winning["resume"]["position"] = 456
                raw_path = source
                if ordinary_alias:
                    raw_path = alias.with_name(source.name)
                    raw_path.symlink_to(source)
                losing = copy.deepcopy(seed)
                losing.update(
                    file=str(raw_path),
                    episodeid=70,
                    tvshowid=61,
                    lastplayed="2026-01-02 12:00:00",
                )
                rows = [winning, losing] if reverse else [losing, winning]
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": rows}, accepted=1
                )
                key = self._assert_winner(case, torrent, source, winning)
                self.assertEqual(
                    case.rows(torrent)[0]["assets"][FIRST + ":0"]["source_path"],
                    str(source),
                )
                self.assertFalse(
                    any(
                        "series:70" in item.get("native_observations", {})
                        for item in case.catalog.state["items"].values()
                    )
                )
                before = copy.deepcopy(case.catalog.state["items"])
                case._reload()
                self.assertEqual(case.catalog.state["items"], before)
                self.assertEqual(
                    self._assert_winner(case, torrent, source, winning), key
                )

    def test_conflicting_duplicate_native_id_preserves_frozen_history(self) -> None:
        """Do not infer a reset from another contradictory row in the same batch."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case = self._new_case()
                source, torrent, seed = self._seed(case)
                alias, first = case._projection_alias(source)
                first.update(
                    episodeid=70,
                    tvshowid=10,
                    playcount=0,
                    lastplayed="2026-01-03 12:00:00",
                )
                second = copy.deepcopy(first)
                second["resume"]["position"] = 0
                self.assertEqual(first["resume"]["position"], 123)
                item = case.rows(torrent)[0]
                self.assertEqual(item["progress"]["position"], 300)
                self.assertEqual(
                    item["progress"]["lastplayed"],
                    case.media._played_at("2026-01-01 12:00:00"),
                )
                self.assertNotIn("series:70", item.get("native_observations", {}))
                before = self._history_state(case)
                rows = [second, first] if reverse else [first, second]
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": rows}, accepted=0
                )
                self.assertEqual(self._history_state(case), before)
                self.assertFalse(
                    any(
                        "series:70" in entry.get("native_observations", {})
                        for entry in case.catalog.state["items"].values()
                    )
                )
                case._assert_ordinary_alias_owner(torrent, source, {"tvdb": "10"}, seed)
                case._assert_projection_alias_unpublished(alias)
                case._reload()
                self.assertEqual(self._history_state(case), before)
                case._assert_ordinary_alias_owner(torrent, source, {"tvdb": "10"}, seed)
                case._assert_projection_alias_unpublished(alias)

    def test_deleted_current_alias_cannot_transfer_conflicting_show(self) -> None:
        """Keep the current source owner when its missing label reports another show."""
        case = self._new_case()
        source, torrent, _seed = self._seed(case)
        alias, accepted = case._projection_alias(source)
        accepted["tvshowid"] = 10
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [accepted]}, accepted=1
        )
        key = self._assert_anchored_combined_owner(case, torrent, source, accepted)
        alias.unlink()
        self.assertTrue(source.is_file())
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())
        self.assertEqual(case.catalog.native_path_owner(alias), (key, False))
        conflicting = copy.deepcopy(accepted)
        conflicting.update(episodeid=70, tvshowid=20, lastplayed="2026-01-03 12:00:00")
        conflicting["resume"]["position"] = 456
        shows = [
            *self._shows(),
            {"tvshowid": 20, "title": "Show", "uniqueid": {"tvdb": "20"}},
        ]
        before = self._history_state(case)
        case._import_alias_case(
            {"tvshows": shows, "episodes": [conflicting]}, accepted=0
        )
        self.assertEqual(self._history_state(case), before)
        self.assertFalse(
            any(
                "series:70" in item.get("native_observations", {})
                for item in case.catalog.state["items"].values()
            )
        )
        case._reload()
        self.assertEqual(self._history_state(case), before)
        self.assertEqual(
            self._assert_anchored_combined_owner(case, torrent, source, accepted), key
        )
        self.assertEqual(case.catalog.native_path_owner(alias), (key, False))
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())

    def test_deleted_current_alias_keeps_duplicate_progress_quarantined(self) -> None:
        """Arbitrate duplicate native rows even after a registered label disappears."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case = self._new_case()
                source, torrent, _seed = self._seed(case)
                alias, accepted = case._projection_alias(source)
                accepted["tvshowid"] = 10
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": [accepted]}, accepted=1
                )
                key = self._assert_anchored_combined_owner(
                    case, torrent, source, accepted
                )
                alias.unlink()
                self.assertTrue(source.is_file())
                self.assertFalse(alias.exists())
                self.assertFalse(alias.is_symlink())
                self.assertEqual(case.catalog.native_path_owner(alias), (key, False))
                first = copy.deepcopy(accepted)
                first.update(episodeid=70, lastplayed="2026-01-03 12:00:00")
                second = copy.deepcopy(first)
                second["resume"]["position"] = 0
                self.assertEqual(first["resume"]["position"], 123)
                self.assertNotIn(
                    "series:70", case.catalog.state["items"][key]["native_observations"]
                )
                before = self._history_state(case)
                rows = [second, first] if reverse else [first, second]
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": rows}, accepted=0
                )
                self.assertEqual(self._history_state(case), before)
                self.assertFalse(
                    any(
                        "series:70" in item.get("native_observations", {})
                        for item in case.catalog.state["items"].values()
                    )
                )
                case._reload()
                self.assertEqual(self._history_state(case), before)
                self.assertEqual(
                    self._assert_anchored_combined_owner(
                        case, torrent, source, accepted
                    ),
                    key,
                )
                self.assertEqual(case.catalog.native_path_owner(alias), (key, False))
                self.assertFalse(alias.exists())
                self.assertFalse(alias.is_symlink())

    def test_continuing_receipt_checks_duplicates_before_freshness(self) -> None:
        """Do not discard a contradictory row before checking its frozen identity."""
        cases = ((300, 456, 70), (123, 0, 63))
        for saved_position, other_position, saved_native_id in cases:
            for reverse in (False, True):
                with self.subTest(
                    saved_position=saved_position,
                    saved_native_id=saved_native_id,
                    reverse=reverse,
                ):
                    case = self._new_case()
                    source, torrent, _seed = self._seed(case)
                    alias, accepted = case._projection_alias(source)
                    accepted.update(episodeid=saved_native_id, tvshowid=10)
                    accepted["resume"]["position"] = saved_position
                    case._import_alias_case(
                        {"tvshows": self._shows(), "episodes": [accepted]}, accepted=1
                    )
                    key = self._assert_anchored_combined_owner(
                        case, torrent, source, accepted
                    )
                    first = copy.deepcopy(accepted)
                    first["episodeid"] = 70
                    second = copy.deepcopy(first)
                    second["resume"]["position"] = other_position
                    observations = case.catalog.state["items"][key][
                        "native_observations"
                    ]
                    self.assertEqual("series:70" in observations, saved_native_id == 70)
                    saved_observation = copy.deepcopy(observations.get("series:70"))
                    before = self._history_state(case)
                    rows = [second, first] if reverse else [first, second]
                    case._import_alias_case(
                        {"tvshows": self._shows(), "episodes": rows}, accepted=0
                    )
                    self.assertEqual(self._history_state(case), before)
                    self.assertEqual(
                        case.catalog.state["items"][key]
                        .get("native_observations", {})
                        .get("series:70"),
                        saved_observation,
                    )
                    case._reload()
                    self.assertEqual(self._history_state(case), before)
                    self.assertEqual(
                        self._assert_anchored_combined_owner(
                            case, torrent, source, accepted
                        ),
                        key,
                    )
                    self.assertEqual(
                        case.catalog.native_path_owner(alias), (key, False)
                    )
                    self.assertTrue(alias.is_symlink())
                    self.assertEqual(alias.resolve(), source.resolve())

    def _pre_receipt_owned_alias(self, case: Any) -> dict[str, Any]:
        """Seed only the ordinary-ingest prefix of the existing correction fixture."""
        name = "Capture.S01E01-E02.mkv"
        torrent = case.torrent(FIRST, "Capture", [name])
        case._migration_instance(torrent, 7)
        source = case.download / name
        key = case._save_id_free_review_history(source)
        migration = _support.migration_fixture.NativeMigrationCompatibilityTests
        migration._write_review_show_nfo(source, "Show A", {"tvdb": "101"})
        source.with_suffix(".nfo").write_text(
            f"<episodedetails><title>{source.stem}</title>"
            "<season>1</season><episode>1</episode>"
            '<uniqueid type="tvdb">10</uniqueid></episodedetails>'
        )

        def legacy_metadata(
            path: Path, _relative: str, observed_torrent: dict, _source: dict
        ) -> dict[str, Any]:
            return {
                "ambiguous": False,
                **case.catalog._episode_metadata(
                    path,
                    observed_torrent,
                    "Show A",
                    case.media._read_nfo(path.with_suffix(".nfo")),
                    number=(1, 1),
                ),
            }

        predecessor = types.MethodType(migration._predecessor_path_metadata, case)
        with (
            patch.object(case.catalog, "_metadata", side_effect=legacy_metadata),
            patch.object(
                case.catalog, "resolve_path_metadata", side_effect=predecessor
            ),
        ):
            self.assertEqual(case.catalog.ingest([torrent], now=102)["errors"], [])
        item = case.rows(torrent)[0]
        self.assertEqual(item["content_key"], key)
        self.assertFalse(item["ambiguous"])
        self.assertEqual((item["season"], item["episode"]), (1, 1))
        asset = item["assets"][FIRST + ":0"]
        alias = Path(asset["library_path"])
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.resolve(), source)
        self.assertTrue(asset["owned_link"])
        self.assertFalse(asset.get("native_label_binding"))
        self.assertFalse(
            any(entry.get("native_label_binding") for entry in item["assets"].values())
        )
        return {
            "torrent": torrent,
            "source": source,
            "key": key,
            "alias": alias,
            "owned_link": copy.deepcopy(asset["owned_link"]),
            "torrent_instance": copy.deepcopy(asset["torrent_instance"]),
        }

    def test_deleted_owned_alias_imports_compatible_history_before_first_receipt(
        self,
    ) -> None:
        """Keep ordinary owned-link history when no native label was acknowledged yet."""
        case = self._new_case()
        fixture = self._pre_receipt_owned_alias(case)
        source, alias, key = fixture["source"], fixture["alias"], fixture["key"]
        self.assertEqual(case.catalog.find_path(source), key)
        alias.unlink()
        self.assertTrue(source.is_file())
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())
        observed = case._migration_episode(
            alias, "Show A", native_id=70, position=900, count=3
        )
        observed["lastplayed"] = "2026-01-03 12:00:00"
        migration = _support.migration_fixture.NativeMigrationCompatibilityTests
        rows = migration._migration_show_rows(observed, "101", "Show A")
        case._import_alias_case(rows, accepted=1)
        item = case.rows(fixture["torrent"])[0]
        self.assertEqual(item["content_key"], key)
        self.assertEqual(case.media._identity.show_ids(item), {"tvdb": "101"})
        self.assertEqual(
            item["progress"],
            {
                **observed["resume"],
                "playcount": observed["playcount"],
                "lastplayed": case.media._played_at(observed["lastplayed"]),
            },
        )
        asset = item["assets"][FIRST + ":0"]
        self.assertEqual(asset["source_path"], str(source))
        self.assertEqual(asset["torrent_instance"], fixture["torrent_instance"])
        self.assertEqual(asset["library_path"], str(alias))
        self.assertEqual(asset["owned_link"], fixture["owned_link"])
        self.assertEqual(case.catalog.state["torrents"][FIRST]["file_keys"], {"0": key})
        self.assertEqual(case.catalog.find_path(source), key)
        state = copy.deepcopy(case.catalog.state["items"])
        case._reload()
        self.assertEqual(case.catalog.state["items"], state)
        self.assertEqual(case.catalog.find_path(source), key)
        self.assertEqual(case.catalog.state["torrents"][FIRST]["file_keys"], {"0": key})
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())

    def test_deleted_external_receipt_retains_compatible_current_history(self) -> None:
        """Resolve the deleted external label through its actual bound legacy receipt."""
        case = self._new_case()
        source, torrent, _seed = self._seed(case)
        alias, accepted = case._projection_alias(source)
        accepted["tvshowid"] = 10
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [accepted]}, accepted=1
        )
        key = self._assert_anchored_combined_owner(case, torrent, source, accepted)
        item = case.rows(torrent)[0]
        current = item["assets"][FIRST + ":0"]
        legacy = next(
            asset
            for asset in item["assets"].values()
            if asset.get("library_path") == str(alias)
        )
        self.assertTrue(legacy["legacy"])
        self.assertIs(
            case.media._identity._bound_label_current(item["assets"], legacy), current
        )
        self.assertNotEqual(current["library_path"], str(alias))
        original_library = current["library_path"]
        incarnation = copy.deepcopy(current["torrent_instance"])
        binding = copy.deepcopy(legacy["native_label_binding"])
        alias.unlink()
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())
        self.assertTrue(source.is_file())
        case._reload()
        self.assertEqual(case.catalog.native_path_owner(alias), (key, False))
        newer = copy.deepcopy(accepted)
        newer.update(episodeid=70, playcount=1, lastplayed="2026-01-03 12:00:00")
        newer["resume"]["position"] = 456
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [newer]}, accepted=1
        )
        self.assertEqual(
            self._assert_anchored_combined_owner(case, torrent, source, newer), key
        )
        item = case.rows(torrent)[0]
        current = item["assets"][FIRST + ":0"]
        self.assertEqual(current["library_path"], original_library)
        self.assertEqual(current["torrent_instance"], incarnation)
        legacy = next(
            asset
            for asset in item["assets"].values()
            if asset.get("library_path") == str(alias)
        )
        self.assertEqual(legacy["native_label_binding"], binding)
        self.assertIs(
            case.media._identity._bound_label_current(item["assets"], legacy), current
        )
        saved = copy.deepcopy(case.catalog.state["items"])
        case._reload()
        self.assertEqual(case.catalog.state["items"], saved)
        self.assertEqual(
            self._assert_anchored_combined_owner(case, torrent, source, newer), key
        )
        self.assertEqual(case.catalog.native_path_owner(alias), (key, False))
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())

    def _missing_registered_alias_with_two_sources(
        self,
    ) -> tuple[Any, Path, Path, Path, dict, str]:
        """Seed two real histories and delete the admitted external label."""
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
        alias, accepted = case._projection_alias(source)
        accepted["tvshowid"] = 10
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [accepted]}, accepted=1
        )
        key = self._assert_anchored_combined_owner(case, first, source, accepted)
        alias.unlink()
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())
        return case, source, other, alias, accepted, key

    def test_missing_alias_recreated_during_final_target_resolution_is_refused(
        self,
    ) -> None:
        """Reject an observed replacement inside the final admitted mutation guard."""
        case, source, other, alias, accepted, key = (
            self._missing_registered_alias_with_two_sources()
        )
        newer = copy.deepcopy(accepted)
        newer.update(episodeid=70, lastplayed="2026-01-03 12:00:00")
        newer["resume"]["position"] = 456
        before = self._history_state(case)
        mappings = {
            digest: copy.deepcopy(case.catalog.state["torrents"][digest]["file_keys"])
            for digest in (FIRST, SECOND)
        }
        identity = case.media._identity
        promote = identity._promote_native_path
        guard = identity._guard_planned_native_alias
        resolve = Path.resolve
        injections = []

        def recreate(probe: Path, *args: Any, **kwargs: Any) -> Path:
            if probe == alias and not injections:
                self.assertFalse(alias.exists())
                self.assertFalse(alias.is_symlink())
                alias.symlink_to(other)
                injections.append(str(probe))
            return resolve(probe, *args, **kwargs)

        def final_guard(state: dict, pending: dict, path: str, instance: Any) -> dict:
            self.assertEqual(str(path), str(alias))
            plan = pending["plans"][str(source)]
            self.assertTrue(plan["started"])
            self.assertIn(str(alias), plan["approved"])
            self.assertIn(pending["observation"], plan["claims"])
            self.assertNotIn(pending["observation"], plan["refused"])
            self.assertFalse(plan["conflict"])
            self.assertEqual(plan["target"], key)
            self.assertEqual(plan["canonical_source"], str(resolve(source)))
            with patch.object(Path, "resolve", new=recreate):
                return guard(state, pending, path, instance)

        def promote_with_race(
            state: dict, recovered: dict, context: dict, pending: dict, torrents: Any
        ) -> dict:
            self.assertEqual(str(context["native_path"]), str(alias))
            with patch.object(
                identity, "_guard_planned_native_alias", side_effect=final_guard
            ) as final_checked:
                try:
                    return promote(state, recovered, context, pending, torrents)
                finally:
                    final_checked.assert_called_once()

        with patch.object(
            identity, "_promote_native_path", side_effect=promote_with_race
        ) as promoted:
            case._import_alias_case(
                {"tvshows": self._shows(), "episodes": [newer]}, accepted=0
            )
        promoted.assert_called_once()
        self.assertEqual(injections, [str(alias)])
        self.assertEqual(alias.resolve(), other.resolve())
        self.assertEqual(self._history_state(case), before)
        self.assertFalse(
            any(
                "series:70" in item.get("native_observations", {})
                for item in case.catalog.state["items"].values()
            )
        )
        case._reload()
        self.assertEqual(self._history_state(case), before)
        for digest, path in ((FIRST, source), (SECOND, other)):
            self.assertEqual(
                case.catalog.state["torrents"][digest]["file_keys"], mappings[digest]
            )
            self.assertEqual(case.catalog.find_path(path), mappings[digest]["0"])

    def test_conflicting_raw_duplicates_cannot_authorize_a_combined_alias(self) -> None:
        """Keep ordinary raw progress while refusing ambiguous label admission."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case = self._new_case()
                source, torrent, seed = self._seed(case)
                item = case.rows(torrent)[0]
                key = item["content_key"]
                assets = copy.deepcopy(item["assets"])
                self.assertNotIn("series:70", item.get("native_observations", {}))
                alias, observed = case._projection_alias(source)
                observed.update(tvshowid=10, lastplayed="2026-01-03 12:00:00")
                first = copy.deepcopy(seed)
                first.update(episodeid=70, lastplayed=observed["lastplayed"])
                first["resume"]["position"] = 123
                second = copy.deepcopy(first)
                second["resume"]["position"] = 456
                raw = [second, first] if reverse else [first, second]
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": [observed, *raw]}, accepted=2
                )
                item = case.rows(torrent)[0]
                self.assertEqual(item["content_key"], key)
                self.assertFalse(item["ambiguous"])
                self.assertEqual((item["season"], item["episode"]), (1, 1))
                self.assertEqual(case.media._identity.show_ids(item), {"tvdb": "10"})
                self.assertEqual(item["assets"], assets)
                self.assertEqual(
                    case.catalog.state["torrents"][FIRST]["file_keys"], {"0": key}
                )
                self.assertEqual(case.catalog.find_path(source), key)
                self.assertIn(item["progress"]["position"], (123, 456))
                self.assertEqual(item["progress"]["total"], first["resume"]["total"])
                self.assertEqual(item["progress"]["playcount"], 0)
                self.assertEqual(
                    item["progress"]["lastplayed"],
                    case.media._played_at(observed["lastplayed"]),
                )
                self.assertNotIn("series:63", item.get("native_observations", {}))
                case._assert_projection_alias_unpublished(alias)
                saved = copy.deepcopy(case.catalog.state["items"])
                case._reload()
                self.assertEqual(case.catalog.state["items"], saved)
                self.assertEqual(case.catalog.find_path(source), key)
                self.assertEqual(
                    case.catalog.state["torrents"][FIRST]["file_keys"], {"0": key}
                )
                case._assert_projection_alias_unpublished(alias)

    def _relocated_external_receipt_case(
        self,
    ) -> tuple[Any, dict, Path, Path, Path, dict, str]:
        """Retain an admitted external label across a proven physical relocation."""
        case = self._new_case()
        source, torrent, _seed = self._seed(case)
        alias, accepted = case._projection_alias(source)
        accepted["tvshowid"] = 10
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [accepted]}, accepted=1
        )
        key = self._assert_anchored_combined_owner(case, torrent, source, accepted)
        item = case.rows(torrent)[0]
        current = item["assets"][FIRST + ":0"]
        legacy = next(
            asset
            for asset in item["assets"].values()
            if asset.get("library_path") == str(alias)
        )
        self.assertTrue(legacy["legacy"])
        self.assertIs(
            case.media._identity._bound_label_current(item["assets"], legacy), current
        )
        self.assertNotEqual(current["library_path"], str(alias))
        incarnation = copy.deepcopy(current["torrent_instance"])
        binding = copy.deepcopy(legacy["native_label_binding"])
        moved, new_source = (
            _support.migration_fixture.NativeMigrationCompatibilityTests._move_combined_fixture(
                case, torrent, source
            )
        )
        self.assertTrue(
            case.media._torrent_module.verified_asset_relocation(
                current, moved, new_source
            )
        )
        self.assertFalse(source.exists())
        self.assertTrue(new_source.is_file())
        self.assertEqual(case.catalog.ingest([moved], now=102)["errors"], [])
        alias.unlink(missing_ok=True)
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())
        case._reload()
        item = case.rows(moved)[0]
        current = item["assets"][FIRST + ":0"]
        legacy = next(
            asset
            for asset in item["assets"].values()
            if asset.get("library_path") == str(alias)
        )
        self.assertEqual(
            self._assert_anchored_combined_owner(case, moved, new_source, accepted), key
        )
        self.assertEqual(legacy["source_path"], str(source))
        self.assertEqual(current["torrent_instance"], incarnation)
        self.assertIn(
            {**incarnation, "source_path": str(source)}, current["retired_instances"]
        )
        self.assertEqual(legacy["native_label_binding"], binding)
        self.assertIs(
            case.media._identity._bound_label_current(item["assets"], legacy), current
        )
        return case, moved, source, new_source, alias, accepted, key

    def test_relocated_deleted_external_receipt_quarantines_duplicate_progress(
        self,
    ) -> None:
        """Keep prior canonical history when a relocated receipt has duplicate rows."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                case, moved, old_source, new_source, alias, accepted, key = (
                    self._relocated_external_receipt_case()
                )
                before = self._history_state(case)
                mapping = copy.deepcopy(
                    case.catalog.state["torrents"][FIRST]["file_keys"]
                )
                first = copy.deepcopy(accepted)
                first.update(
                    episodeid=70, playcount=0, lastplayed="2026-01-03 12:00:00"
                )
                first["resume"]["position"] = 123
                second = copy.deepcopy(first)
                second["resume"]["position"] = 456
                self.assertNotIn(
                    "series:70",
                    case.catalog.state["items"][key].get("native_observations", {}),
                )
                rows = [second, first] if reverse else [first, second]
                case._import_alias_case(
                    {"tvshows": self._shows(), "episodes": rows}, accepted=0
                )
                self.assertEqual(self._history_state(case), before)
                self.assertEqual(
                    self._assert_anchored_combined_owner(
                        case, moved, new_source, accepted
                    ),
                    key,
                )
                self.assertNotIn(
                    "series:70",
                    case.catalog.state["items"][key].get("native_observations", {}),
                )
                case._reload()
                self.assertEqual(self._history_state(case), before)
                self.assertEqual(
                    case.catalog.state["torrents"][FIRST]["file_keys"], mapping
                )
                self.assertEqual(case.catalog.find_path(new_source), key)
                self.assertFalse(old_source.exists())
                self.assertFalse(alias.exists())
                self.assertFalse(alias.is_symlink())
                self.assertTrue(new_source.is_file())

    def test_relocated_deleted_external_receipt_retains_compatible_progress(
        self,
    ) -> None:
        """Import newer compatible history through the same proven external receipt."""
        case, moved, old_source, new_source, alias, accepted, key = (
            self._relocated_external_receipt_case()
        )
        current_before = copy.deepcopy(
            case.catalog.state["items"][key]["assets"][FIRST + ":0"]
        )
        other_before = self._history_state(case)
        other_before.pop(key)
        mapping = copy.deepcopy(case.catalog.state["torrents"][FIRST]["file_keys"])
        newer = copy.deepcopy(accepted)
        newer.update(episodeid=70, playcount=1, lastplayed="2026-01-03 12:00:00")
        newer["resume"]["position"] = 456
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [newer]}, accepted=1
        )
        self.assertEqual(
            self._assert_anchored_combined_owner(case, moved, new_source, newer), key
        )
        item = case.rows(moved)[0]
        current = item["assets"][FIRST + ":0"]
        self.assertEqual(current["source_path"], str(new_source))
        self.assertEqual(current["library_path"], current_before["library_path"])
        self.assertEqual(
            current["torrent_instance"], current_before["torrent_instance"]
        )
        self.assertEqual(
            current["retired_instances"], current_before["retired_instances"]
        )
        self.assertTrue(
            any(
                asset.get("library_path") == str(alias)
                and case.media._identity._bound_label_current(item["assets"], asset)
                is current
                for asset in item["assets"].values()
            )
        )
        other_after = self._history_state(case)
        other_after.pop(key)
        self.assertEqual(other_after, other_before)
        self.assertEqual(case.catalog.state["torrents"][FIRST]["file_keys"], mapping)
        saved = copy.deepcopy(case.catalog.state["items"])
        case._reload()
        self.assertEqual(case.catalog.state["items"], saved)
        self.assertEqual(
            self._assert_anchored_combined_owner(case, moved, new_source, newer), key
        )
        self.assertEqual(case.catalog.state["torrents"][FIRST]["file_keys"], mapping)
        self.assertFalse(old_source.exists())
        self.assertFalse(alias.exists())
        self.assertFalse(alias.is_symlink())
        self.assertTrue(new_source.is_file())

    def _second_relocated_shared_receipt(self, shared: Path) -> dict[str, Any]:
        """Admit and save the second receipt in its own real catalogue."""
        case = self._new_case()
        torrent = case.torrent(SECOND, "Show", ["Show.S01E02.mkv"])
        case._migration_instance(torrent, 8)
        self.assertEqual(case.catalog.ingest([torrent], now=103)["errors"], [])
        source = case.download / "Show.S01E02.mkv"
        raw = case._migration_episode(
            source, "Show", native_id=80, position=211, count=0
        )
        raw.update(tvshowid=10, season=1, episode=2, lastplayed="2026-01-01 12:00:00")
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [raw]}, accepted=1
        )
        self.assertFalse(shared.exists())
        self.assertFalse(shared.is_symlink())
        shared.symlink_to(source)
        accepted = case._migration_episode(
            shared, "Show", native_id=81, position=211, count=0
        )
        alias = Path(accepted["file"])
        self.assertEqual(alias, shared)
        accepted.update(episodeid=81, tvshowid=10, lastplayed="2026-01-03 12:00:00")
        accepted["resume"]["position"] = 211
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [accepted]}, accepted=1
        )
        item = case.rows(torrent)[0]
        key = item["content_key"]
        current = item["assets"][SECOND + ":0"]
        incarnation = copy.deepcopy(current["torrent_instance"])
        second_root = case.root / "second-move"
        second_root.mkdir()
        moved, new_source = (
            _support.migration_fixture.NativeMigrationCompatibilityTests._move_combined_fixture(
                types.SimpleNamespace(root=second_root), torrent, source
            )
        )
        self.assertTrue(
            case.media._torrent_module.verified_asset_relocation(
                current, moved, new_source
            )
        )
        self.assertEqual(case.catalog.ingest([moved], now=104)["errors"], [])
        self.assertFalse(source.exists())
        self.assertTrue(new_source.is_file())
        current = case.rows(moved)[0]["assets"][SECOND + ":0"]
        self.assertEqual(current["torrent_instance"], incarnation)
        self.assertIn(
            {**incarnation, "source_path": str(source)}, current["retired_instances"]
        )
        saved = copy.deepcopy(case.catalog.state)
        case.catalog.save()
        case._reload()
        self.assertEqual(case.catalog.state, saved)
        item = case.rows(moved)[0]
        current = item["assets"][SECOND + ":0"]
        legacy = next(
            asset
            for asset in item["assets"].values()
            if asset.get("library_path") == str(shared)
        )
        self.assertIs(
            case.media._identity._bound_label_current(item["assets"], legacy), current
        )
        return {
            "torrent": moved,
            "source": new_source,
            "key": key,
            "state": copy.deepcopy(case.catalog.state),
        }

    def _competing_relocated_receipt_case(self) -> dict[str, Any]:
        """Compose independently admitted saved receipts into a collision state."""
        case, first, _old_source, first_source, shared, accepted, first_key = (
            self._relocated_external_receipt_case()
        )
        unique = shared.with_name("Show.S01E01-E04.mkv")
        unique.symlink_to(first_source)
        admitted = copy.deepcopy(accepted)
        admitted.update(
            file=str(unique), episodeid=64, lastplayed="2026-01-03 12:00:00"
        )
        admitted["resume"]["position"] = 300
        case._import_alias_case(
            {"tvshows": self._shows(), "episodes": [admitted]}, accepted=1
        )
        second = self._second_relocated_shared_receipt(shared)
        self.assertNotEqual(first_key, second["key"])
        # Compose retained history; ordinary same-catalogue ingress rejects B.
        for collection in ("items", "torrents", "sources"):
            incoming = second["state"][collection]
            self.assertFalse(set(case.catalog.state[collection]) & set(incoming))
            case.catalog.state[collection].update(copy.deepcopy(incoming))
        case.catalog.save()
        for alias in (unique, shared):
            alias.unlink(missing_ok=True)
            self.assertFalse(alias.exists())
            self.assertFalse(alias.is_symlink())
        case._reload()
        items = case.catalog.state["items"]
        owners = {}
        for alias in (unique, shared):
            owners[str(alias)] = {
                key
                for key, item in items.items()
                for asset in item["assets"].values()
                if asset.get("library_path") == str(alias)
                and case.media._identity._bound_label_current(item["assets"], asset)
                is not None
            }
        self.assertEqual(owners[str(unique)], {first_key})
        self.assertEqual(owners[str(shared)], {first_key, second["key"]})
        self.assertEqual(case.catalog.native_path_owner(shared), (None, True))
        self.assertFalse(case.media._identity.native_alias_unverified(items, shared))
        self.assertEqual(
            items[first_key]["assets"][FIRST + ":0"]["source_path"],
            str(first_source),
        )
        self.assertEqual(
            items[second["key"]]["assets"][SECOND + ":0"]["source_path"],
            str(second["source"]),
        )
        newer_unique = copy.deepcopy(admitted)
        newer_unique.update(episodeid=84, lastplayed="2026-01-04 12:00:00")
        newer_unique["resume"]["position"] = 400
        newer_shared = copy.deepcopy(accepted)
        newer_shared.update(episodeid=85, lastplayed="2026-01-05 12:00:00")
        newer_shared["resume"]["position"] = 900
        return {
            "case": case,
            "first": first,
            "first_source": first_source,
            "first_key": first_key,
            "second": second,
            "unique": newer_unique,
            "shared": newer_shared,
        }

    def test_competing_receipt_cannot_borrow_a_unique_alias_plan(self) -> None:
        """Keep ambiguous B history detached while unique A updates its owner."""
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                setup = self._competing_relocated_receipt_case()
                case = setup["case"]
                first_key, second_key = setup["first_key"], setup["second"]["key"]
                before = self._history_state(case)
                assets = {
                    key: copy.deepcopy(before[key]["assets"])
                    for key in (first_key, second_key)
                }
                mappings = {
                    digest: copy.deepcopy(
                        case.catalog.state["torrents"][digest]["file_keys"]
                    )
                    for digest in (FIRST, SECOND)
                }
                rows = [setup["unique"], setup["shared"]]
                if reverse:
                    rows.reverse()
                shows = self._shows()
                controller, writes = case._controller(
                    {"tvshows": shows, "episodes": rows}
                )
                try:
                    metadata = controller._native_metadata(
                        setup["shared"],
                        "series",
                        {row["tvshowid"]: row for row in shows},
                    )
                    self.assertTrue(metadata["ambiguous"])
                    self.assertNotIn(metadata["content_key"], {first_key, second_key})
                    result = controller.import_library(restore=False)
                finally:
                    controller.close()
                self.assertEqual(result["episodes"], 2)
                self.assertEqual(writes, [])
                self.assertEqual(
                    self._assert_anchored_combined_owner(
                        case, setup["first"], setup["first_source"], setup["unique"]
                    ),
                    first_key,
                )
                self.assertEqual(
                    self._history_state(case)[second_key], before[second_key]
                )
                for key in (first_key, second_key):
                    self.assertEqual(
                        case.catalog.state["items"][key]["assets"], assets[key]
                    )
                for digest in (FIRST, SECOND):
                    self.assertEqual(
                        case.catalog.state["torrents"][digest]["file_keys"],
                        mappings[digest],
                    )
                detached = case.catalog.state["items"][metadata["content_key"]]
                self.assertEqual(detached["assets"], {})
                self.assertEqual(detached["progress"]["position"], 900)
                saved = copy.deepcopy(case.catalog.state["items"])
                case._reload()
                self.assertEqual(case.catalog.state["items"], saved)
                self.assertEqual(
                    case.catalog.find_path(setup["first_source"]), first_key
                )
                self.assertEqual(
                    case.catalog.find_path(setup["second"]["source"]), second_key
                )

    def _numbered_receipt_history_outcome(self, *, newer_first: bool) -> dict[str, Any]:
        """Keep a refused supplemental identity out of the retained history."""
        case, moved, _old_source, source, _alias, accepted, key = (
            self._relocated_external_receipt_case()
        )
        before = self._history_state(case)
        self.assertEqual(case.media._identity.show_ids(before[key]), {"tvdb": "10"})
        self.assertTrue(key.startswith("file:"))
        mapping = copy.deepcopy(case.catalog.state["torrents"][FIRST]["file_keys"])
        older = copy.deepcopy(accepted)
        older.update(
            episodeid=70,
            tvshowid=62,
            season=1,
            episode=1,
            lastplayed="2026-01-03 12:00:00",
        )
        older["resume"]["position"] = 211
        newer = copy.deepcopy(older)
        newer.update(episodeid=71, tvshowid=61, lastplayed="2026-01-04 12:00:00")
        newer["resume"]["position"] = 456
        controller, writes = case._controller(
            {
                "tvshows": self._shows(),
                "episodes": [newer, older] if newer_first else [older, newer],
            }
        )
        try:
            result = controller.import_library(restore=False)
        finally:
            controller.close()
        self.assertEqual(result["episodes"], 1)
        self.assertEqual(writes, [])
        item = case.rows(moved)[0]
        self.assertEqual(item["content_key"], key)
        self.assertEqual(set(case.catalog.state["items"]), set(before))
        self.assertEqual(
            case.media._identity.show_ids(item), {"tvdb": "10", "imdb": "ttA"}
        )
        self.assertTrue(item["ambiguous"])
        self.assertEqual((item["season"], item["episode"]), (None, None))
        self.assertEqual(
            item["progress"],
            {
                **newer["resume"],
                "playcount": newer["playcount"],
                "lastplayed": case.media._played_at(newer["lastplayed"]),
            },
        )
        self.assertEqual(item["assets"], before[key]["assets"])
        self.assertEqual(case.catalog.find_path(source), key)
        self.assertEqual(case.catalog.state["torrents"][FIRST]["file_keys"], mapping)
        self.assertIn("series:71", item["native_observations"])
        self.assertFalse(
            any(
                "series:70" in row.get("native_observations", {})
                for row in case.catalog.state["items"].values()
            )
        )
        before.pop(key)
        for historical in before.values():
            self.assertEqual(historical["show_provider_ids"], {"tvdb": "10"})
            historical["show_provider_ids"] = {"tvdb": "10", "imdb": "ttA"}
        others = self._history_state(case)
        others.pop(key)
        self.assertEqual(others, before)
        saved = copy.deepcopy(case.catalog.state["items"])
        case._reload()
        self.assertEqual(case.catalog.state["items"], saved)
        self.assertEqual(case.catalog.find_path(source), key)
        self.assertEqual(case.catalog.state["torrents"][FIRST]["file_keys"], mapping)
        return {
            "episodes": result["episodes"],
            "item_count": len(saved),
            "show_ids": case.media._identity.show_ids(item),
            "progress": copy.deepcopy(item["progress"]),
            "ambiguous": item["ambiguous"],
            "numbering": (item["season"], item["episode"]),
        }

    def test_numbered_refusal_uses_frozen_owner_identity_in_both_orders(self) -> None:
        """Preserve the same winning history before and after ID enrichment."""
        outcomes = []
        for newer_first in (False, True):
            with self.subTest(newer_first=newer_first):
                outcomes.append(
                    self._numbered_receipt_history_outcome(newer_first=newer_first)
                )
        self.assertEqual(outcomes[0], outcomes[1])
