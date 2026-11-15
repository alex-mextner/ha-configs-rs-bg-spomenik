"""Reconcile observed edits and equal native timestamps before restoration."""

# Preserve standalone unittest discovery and concrete assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import json
import runpy
import types
import unittest
from pathlib import Path
from typing import Any

baseline = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_host_native_resume_clear.py")))
)


class NativeHistoryEditTests(baseline.NativeResumeClearTests):
    """Retain the native-clear controls while testing both enumeration orders."""

    def _reload_saved_catalogue(self) -> dict[str, Any]:
        saved = json.loads(self.catalog.path.read_text())
        self.catalog = self.media.MediaCatalog(
            self.base / "state",
            self.base / "library",
            self.base / "torrents",
            minimum_size=1,
        )
        self.assertEqual(self.catalog.state, saved)
        self.controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                self._rpc, None, None, lambda: True, lambda *_args, **_kwargs: None
            ),
        )
        return next(iter(self.catalog.state["items"].values()))

    def _positive_edit(self, *, reverse: bool) -> None:
        item = self._establish()
        changed = self.rows[0]
        changed["resume"]["position"] = 150
        if reverse:
            self.rows.reverse()
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 150)
        self.assertEqual(item["progress"]["playcount"], 0)
        self.assertGreater(item["native_edit_at"], 0)
        self.assertEqual(
            item["native_observations"]["movies:1"]["edit_at"],
            item["native_edit_at"],
        )
        self.assertTrue(all(row["resume"]["position"] == 150 for row in self.rows))
        self.assertFalse(
            any(
                call["movieid"] == 1 and call["resume"]["position"] == 200
                for call in self.setters
            )
        )
        watermark = item["native_edit_at"]
        item = self._reload_saved_catalogue()
        self.now.return_value += 30
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 150)
        self.assertEqual(item["native_edit_at"], watermark)

    def test_observed_positive_edit_precedes_unchanged_newer_encode(self) -> None:
        self._positive_edit(reverse=False)

    def test_observed_positive_edit_follows_unchanged_newer_encode(self) -> None:
        self._positive_edit(reverse=True)

    def _equal_timestamp(self, *, reverse: bool) -> None:
        self.rows[1]["lastplayed"] = self.rows[0]["lastplayed"]
        self.rows[1]["playcount"] = 1
        self.rows[1]["resume"]["position"] = 700
        if reverse:
            self.rows.reverse()
        self.controller.import_library(restore=True)
        self.assertEqual(len(self.catalog.state["items"]), 1)
        item = next(iter(self.catalog.state["items"].values()))
        self.assertEqual(item["progress"]["position"], 700)
        self.assertEqual(item["progress"]["playcount"], 1)
        self.assertEqual(item.get("native_edit_at", 0), 0)
        for row in self.rows:
            self.assertEqual(row["playcount"], 1)
            self.assertEqual(row["resume"]["position"], 700)
        self.assertFalse(
            any(
                call["movieid"] == 2 and call["playcount"] == 0 for call in self.setters
            )
        )
        item = self._reload_saved_catalogue()
        self.setters.clear()
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 700)
        self.assertEqual(item["progress"]["playcount"], 1)
        self.assertEqual(self.setters, [])

    def test_equal_timestamp_uses_watched_progress_from_later_row(self) -> None:
        self._equal_timestamp(reverse=False)

    def test_equal_timestamp_keeps_watched_progress_from_first_row(self) -> None:
        self._equal_timestamp(reverse=True)

    def _next_encode_edit(self, *, reverse: bool) -> None:
        self._positive_edit(reverse=reverse)
        second = next(row for row in self.rows if row["movieid"] == 2)
        second["resume"]["position"] = 250
        self.now.return_value += 30
        self.controller.import_library(restore=True)
        item = next(iter(self.catalog.state["items"].values()))
        self.assertEqual(item["progress"]["position"], 250)
        self.assertTrue(all(row["resume"]["position"] == 250 for row in self.rows))
        self.assertEqual(
            item["native_observations"]["movies:2"]["edit_at"],
            item["native_edit_at"],
        )
        watermark = item["native_edit_at"]
        item = self._reload_saved_catalogue()
        self.now.return_value += 30
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 250)
        self.assertEqual(item["native_edit_at"], watermark)

    def test_later_edit_on_restored_encode_is_honored_in_native_order(self) -> None:
        self._next_encode_edit(reverse=False)

    def test_later_edit_on_restored_encode_is_honored_in_reverse_order(self) -> None:
        self._next_encode_edit(reverse=True)

    def _competing_native_edits(self, *, reverse: bool) -> None:
        item = self._establish()
        first, second = self.rows
        first["title"], second["title"] = "First native title", "Second native title"
        first["resume"]["position"] = 300
        first["lastplayed"] = "2020-01-03 10:00:00"
        second["resume"]["position"] = 450
        second["lastplayed"] = "2020-01-03 10:00:30"
        if reverse:
            self.rows.reverse()
        self.controller.import_library(restore=False)
        self.assertEqual(item["progress"]["position"], 450)
        self.assertEqual(item["title"], self.rows[-1]["title"])
        self.assertEqual(self.setters, [])
        observations = item["native_observations"]
        self.assertEqual(observations["movies:1"]["progress"]["position"], 300)
        self.assertEqual(observations["movies:2"]["progress"]["position"], 450)
        self.assertGreater(
            observations["movies:2"]["progress"]["lastplayed"],
            observations["movies:1"]["progress"]["lastplayed"],
        )
        item = self._reload_saved_catalogue()
        self.now.return_value += 30
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 450)
        self.assertEqual([row["resume"]["position"] for row in self.rows], [450, 450])
        self.assertTrue(self.setters)
        self.assertTrue(all(call["resume"]["position"] == 450 for call in self.setters))
        self.assertFalse(any(call["movieid"] == 2 for call in self.setters))

    def test_newest_competing_edit_wins_in_native_order(self) -> None:
        self._competing_native_edits(reverse=False)

    def test_newest_competing_edit_wins_in_reverse_order(self) -> None:
        self._competing_native_edits(reverse=True)

    def _reset_with_concurrent_playback(
        self, *, reverse: bool, position: int, unwatched: bool = False
    ) -> None:
        for row in self.rows:
            row["playcount"] = int(unwatched)
        self.controller.import_library(restore=False)
        item = next(iter(self.catalog.state["items"].values()))
        self.assertEqual(item["progress"]["position"], 200)
        reset, playback = self.rows
        original_time = reset["lastplayed"]
        reset["resume"]["position"] = 0
        reset["playcount"] = 0
        playback["resume"]["position"] = position
        playback["lastplayed"] = "2020-01-03 10:00:00"
        if reverse:
            self.rows.reverse()
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 0)
        self.assertEqual(item["progress"]["playcount"], 0)
        self.assertEqual(reset["lastplayed"], original_time)
        self.assertTrue(all(row["resume"]["position"] == 0 for row in self.rows))
        self.assertTrue(all(row["playcount"] == 0 for row in self.rows))
        self.assertFalse(
            any(
                call["movieid"] == reset["movieid"]
                and (call["resume"]["position"] > 0 or call["playcount"] > 0)
                for call in self.setters
            )
        )
        watermark = item["native_edit_at"]
        item = self._reload_saved_catalogue()
        self.setters.clear()
        self.now.return_value += 30
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"]["position"], 0)
        self.assertEqual(item["progress"]["playcount"], 0)
        self.assertEqual(item["native_edit_at"], watermark)
        self.assertEqual(self.setters, [])

    def test_clear_precedes_concurrent_resume_advance(self) -> None:
        self._reset_with_concurrent_playback(reverse=False, position=300)

    def test_clear_follows_concurrent_resume_advance(self) -> None:
        self._reset_with_concurrent_playback(reverse=True, position=300)

    def test_clear_precedes_timestamp_only_advance(self) -> None:
        self._reset_with_concurrent_playback(reverse=False, position=200)

    def test_clear_follows_timestamp_only_advance(self) -> None:
        self._reset_with_concurrent_playback(reverse=True, position=200)

    def test_unwatched_reset_precedes_concurrent_playback(self) -> None:
        self._reset_with_concurrent_playback(
            reverse=False, position=450, unwatched=True
        )

    def test_unwatched_reset_follows_concurrent_playback(self) -> None:
        self._reset_with_concurrent_playback(reverse=True, position=450, unwatched=True)

    @staticmethod
    def _native_change(position: int, count: int, day: str) -> dict[str, Any]:
        return {
            "resume": {"position": position, "total": 1800},
            "playcount": count,
            "lastplayed": day + " 10:00:00" if day else "",
        }

    def _arbitrate_pair(
        self,
        changes: tuple[dict[str, Any], dict[str, Any]],
        winner: int,
        *,
        reverse: bool,
        initial_count: int = 0,
    ) -> None:
        for row in self.rows:
            row["playcount"] = initial_count
        self.controller.import_library(restore=False)
        item = next(iter(self.catalog.state["items"].values()))
        for row, change in zip(self.rows, changes, strict=True):
            row.update(change)
        expected = self.controller._native_progress(self.rows[winner])
        winner_id = self.rows[winner]["movieid"]
        if reverse:
            self.rows.reverse()
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"], expected)
        self.assertGreater(item["native_edit_at"], 0)
        self.assertFalse(any(call["movieid"] == winner_id for call in self.setters))
        for row in self.rows:
            self.assertEqual(self.controller._native_progress(row), expected)
        watermark = item["native_edit_at"]
        item = self._reload_saved_catalogue()
        self.setters.clear()
        self.now.return_value += 30
        self.controller.import_library(restore=True)
        self.assertEqual(item["progress"], expected)
        self.assertEqual(item["native_edit_at"], watermark)
        self.assertEqual(self.setters, [])

    def _competing_count_resets(self, *, reverse: bool) -> None:
        self._arbitrate_pair(
            (
                self._native_change(125, 0, "2020-01-03"),
                self._native_change(475, 1, "2020-01-04"),
            ),
            1,
            reverse=reverse,
            initial_count=2,
        )

    def test_newer_count_reset_wins_in_native_order(self) -> None:
        self._competing_count_resets(reverse=False)

    def test_newer_count_reset_wins_in_reverse_order(self) -> None:
        self._competing_count_resets(reverse=True)

    def _clear_and_count_reset(self, *, reverse: bool) -> None:
        self._arbitrate_pair(
            (
                self._native_change(0, 2, "2020-01-03"),
                self._native_change(200, 1, "2020-01-02"),
            ),
            0,
            reverse=reverse,
            initial_count=2,
        )

    def test_newer_clear_precedes_older_count_reset(self) -> None:
        self._clear_and_count_reset(reverse=False)

    def test_newer_clear_follows_older_count_reset(self) -> None:
        self._clear_and_count_reset(reverse=True)

    def _completion_and_playback(self, *, reverse: bool, flagged: bool = False) -> None:
        completed = self._native_change(0, 1, "2020-01-03")
        if flagged:
            completed["_native_history_reset"] = True
        self._arbitrate_pair(
            (completed, self._native_change(450, 0, "2020-01-04")),
            1,
            reverse=reverse,
        )

    def test_completion_precedes_newer_playback(self) -> None:
        self._completion_and_playback(reverse=False)

    def test_completion_follows_newer_playback(self) -> None:
        self._completion_and_playback(reverse=True)

    def test_completion_cannot_claim_zero_count_history_reset(self) -> None:
        self._completion_and_playback(reverse=True, flagged=True)

    def _clear_and_completion(self, *, reverse: bool) -> None:
        self._arbitrate_pair(
            (
                self._native_change(0, 0, "2020-01-01"),
                self._native_change(0, 1, "2020-01-03"),
            ),
            0,
            reverse=reverse,
        )

    def test_explicit_clear_precedes_ordinary_completion(self) -> None:
        self._clear_and_completion(reverse=False)

    def test_explicit_clear_follows_ordinary_completion(self) -> None:
        self._clear_and_completion(reverse=True)


if __name__ == "__main__":
    unittest.main()
