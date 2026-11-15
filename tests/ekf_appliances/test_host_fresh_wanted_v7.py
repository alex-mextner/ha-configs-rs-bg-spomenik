"""Recheck actual Transmission selection and capacity before automatic starts."""

# Keep nonpackage unittest discovery and concrete assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import copy
import runpy
import unittest
from pathlib import Path
from typing import Any

JsonObject = dict[str, Any]
FIXTURES = runpy.run_path(
    str(Path(__file__).with_name("test_host_kodi_queue_boundaries_v6.py"))
)


class FreshWantedTests(unittest.TestCase):
    """Exercise the real apply/start cycle with independent native snapshot copies."""

    @classmethod
    def setUpClass(cls) -> None:
        FIXTURES["QueueBoundaryTests"].setUpClass()

    def setUp(self) -> None:
        self.env = FIXTURES["QueueBoundaryTests"](methodName="runTest")
        self.env.setUp()
        self.addCleanup(self.env.doCleanups)
        self.controller, self.first, _calls = self.env.build(episodes=20)
        self.first["status"] = 0
        self.rows = [self.first]
        self.calls = []
        self.mode = "unchanged"
        self.changed = False
        self.lose_read = False
        self.env.free = 64 * 1024
        self.controller.torrents = self._snapshots
        self.controller.torrent_rpc_bound = self._mutate

    def _second(self) -> JsonObject:
        row = copy.deepcopy(self.first)
        directory = self.env.base / "second-downloads"
        directory.mkdir()
        row.update(
            id=8, hashString="b" * 40, name="Other.S01", downloadDir=str(directory)
        )
        for file in row["files"]:
            file["name"] = file["name"].replace("Show", "Other")
        self.controller.catalog.register_source(
            {
                "hash": row["hashString"],
                "media_type": "series",
                "managed_queue": True,
                "start_after_setup": True,
                "creation_instance": {
                    "id": row["id"],
                    "daemon_epoch": row["_daemon_epoch"],
                },
            }
        )
        self.rows.append(row)
        return row

    def _snapshots(self) -> list[JsonObject]:
        if self.lose_read:
            self.lose_read = False
            message = "fixture_post_selection_read_lost"
            raise OSError(message)
        return copy.deepcopy(self.rows)

    @staticmethod
    def _select(row: JsonObject, arguments: JsonObject) -> None:
        for field, wanted in (("files-wanted", True), ("files-unwanted", False)):
            for index in arguments.get(field, []):
                row["fileStats"][index]["wanted"] = wanted

    def _after_set(self, row: JsonObject) -> None:
        if self.mode in {"expanded-paused", "expanded-running", "lost-read"}:
            for stat in row["fileStats"]:
                stat["wanted"] = True
        if self.mode in {
            "expanded-running",
            "lost-read",
            "replacement",
            "low-disk-running",
        }:
            row["status"] = 4
        if self.mode in {"low-disk", "low-disk-running"}:
            self.env.free = 5 * 1024
        if self.mode == "owner-pause":
            row["status"] = 0
        if self.mode == "replacement":
            row.update(
                id=27,
                _daemon_epoch=FIXTURES["RESTARTED_EPOCH"],
                _rpc_session="replacement",
            )
        if self.mode == "session-rotation":
            row["_rpc_session"] = "fixture-rotated-session"
        if self.mode == "lost-read":
            self.lose_read = True
        if self.mode == "owner-shrink":
            for stat in row["fileStats"]:
                stat["wanted"] = False

    def _mutate(
        self, method: str, arguments: JsonObject, current: JsonObject
    ) -> JsonObject:
        matches = [row for row in self.rows if row["id"] == current["id"]]
        self.assertEqual(len(matches), 1)
        row = matches[0]
        self.assertEqual(arguments["ids"], [row["id"]])
        self.assertEqual(current["hashString"], row["hashString"])
        self.assertEqual(current["_daemon_epoch"], row["_daemon_epoch"])
        self.assertEqual(current["_rpc_session"], row["_rpc_session"])
        self.calls.append((row["hashString"], method, copy.deepcopy(arguments)))
        if method == "torrent-set":
            self._select(row, arguments)
            if row is self.first and not self.changed:
                self.changed = True
                self._after_set(row)
        elif method == "torrent-start":
            row["status"] = 4
            if row is self.first and self.mode == "lost-start":
                message = "fixture_start_response_lost"
                raise OSError(message)
        elif method == "torrent-stop":
            row["status"] = 0
        else:
            message = "unexpected native mutation: " + method
            raise AssertionError(message)
        return {}

    def _refresh(self) -> dict[str, JsonObject]:
        result = self.controller.refresh(scan=False)
        return {plan["torrent_hash"]: plan for plan in result["queue"]}

    def _first_methods(self) -> list[str]:
        return [
            method
            for digest, method, _args in self.calls
            if digest == self.first["hashString"]
        ]

    def test_paused_owner_expansion_cancels_start_without_overriding_files(
        self,
    ) -> None:
        self.mode = "expanded-paused"
        plan = self._refresh()[self.first["hashString"]]
        self.assertNotIn("torrent-start", self._first_methods())
        self.assertEqual(plan["status"], "setup_cancelled")
        self.assertEqual(plan["reason"], "wanted_files_changed")
        self.assertIs(plan["paused"], expr2=True)
        self.assertEqual(self.first["status"], 0)
        self.assertTrue(all(stat["wanted"] for stat in self.first["fileStats"]))
        source = self.controller.catalog.state["sources"][self.first["hashString"]]
        self.assertFalse(source["start_after_setup"])
        self.calls.clear()
        self._refresh()
        self.assertEqual(self.calls, [])

    def test_running_owner_expansion_reserves_actual_twenty_for_next_torrent(
        self,
    ) -> None:
        second = self._second()
        self.mode = "expanded-running"
        self.env.free = 25 * 1024
        plans = self._refresh()
        first = plans[self.first["hashString"]]
        self.assertIs(first["paused"], expr2=False)
        self.assertEqual(first["reason"], "wanted_files_changed")
        self.assertEqual(first["required_bytes"], 20 * 1024)
        self.assertEqual(self.first["status"], 4)
        self.assertEqual(self._first_methods(), ["torrent-set"])
        self.assertEqual(plans[second["hashString"]]["status"], "low_disk")
        self.assertEqual(plans[second["hashString"]]["free_bytes"], 5 * 1024)
        self.assertFalse(
            any(digest == second["hashString"] for digest, _method, _args in self.calls)
        )

    def test_fresh_capacity_drop_refuses_start_and_preserves_selection(self) -> None:
        self.mode = "low-disk"
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "low_disk")
        self.assertIs(plan["paused"], expr2=True)
        self.assertEqual(self._first_methods(), ["torrent-set"])
        self.assertEqual(sum(stat["wanted"] for stat in self.first["fileStats"]), 10)
        self.assertEqual(self.first["status"], 0)

    def test_fresh_running_low_disk_is_reported_paused_only_after_verified_stop(
        self,
    ) -> None:
        self.mode = "low-disk-running"
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "low_disk")
        self.assertIs(plan["paused"], expr2=True)
        self.assertEqual(self._first_methods(), ["torrent-set", "torrent-stop"])
        self.assertEqual(self.first["status"], 0)

    def test_unchanged_selection_starts_exactly_ten_with_original_binding(self) -> None:
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "queued")
        self.assertEqual(self._first_methods(), ["torrent-set", "torrent-start"])
        self.assertEqual(sum(stat["wanted"] for stat in self.first["fileStats"]), 10)
        self.assertEqual(self.first["status"], 4)

    def test_owner_pause_between_selection_and_start_is_preserved(self) -> None:
        self.mode = "owner-pause"
        self.first["status"] = 4
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "setup_cancelled")
        self.assertIs(plan["paused"], expr2=True)
        self.assertEqual(self._first_methods(), ["torrent-set"])
        self.assertEqual(self.first["status"], 0)

    def test_replacement_after_selection_cannot_start_or_release_stale_reservation(
        self,
    ) -> None:
        second = self._second()
        self.mode = "replacement"
        plans = self._refresh()
        first = plans[self.first["hashString"]]
        self.assertNotIn("paused", first)
        self.assertIs(first["state_unknown"], expr2=True)
        self.assertEqual(self._first_methods(), ["torrent-set"])
        self.assertFalse(
            any(digest == second["hashString"] for digest, _method, _args in self.calls)
        )
        self.assertTrue(self.controller.queue_snapshot_uncertain)

    def test_lost_post_set_read_blocks_later_torrent_mutations(self) -> None:
        second = self._second()
        self.mode = "lost-read"
        self._refresh()
        self.assertEqual(self._first_methods(), ["torrent-set"])
        self.assertFalse(
            any(digest == second["hashString"] for digest, _method, _args in self.calls)
        )
        self.assertTrue(self.controller.queue_snapshot_uncertain)

    def test_lost_start_reply_does_not_claim_paused_or_mutate_next_torrent(
        self,
    ) -> None:
        second = self._second()
        self.mode = "lost-start"
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "start_retry_required")
        self.assertNotIn("paused", plan)
        self.assertIs(plan["state_unknown"], expr2=True)
        self.assertEqual(self.first["status"], 4)
        self.assertFalse(
            any(digest == second["hashString"] for digest, _method, _args in self.calls)
        )
        self.assertTrue(self.controller.queue_snapshot_uncertain)

    def test_legitimate_session_rotation_uses_the_fresh_verified_snapshot(self) -> None:
        self.mode = "session-rotation"
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "queued")
        self.assertEqual(self._first_methods(), ["torrent-set", "torrent-start"])
        self.assertEqual(self.first["_rpc_session"], "fixture-rotated-session")

    def test_owner_deselection_is_preserved_without_automatic_start(self) -> None:
        self.mode = "owner-shrink"
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "setup_cancelled")
        self.assertEqual(plan["reason"], "wanted_files_changed")
        self.assertEqual(self._first_methods(), ["torrent-set"])
        self.assertFalse(any(stat["wanted"] for stat in self.first["fileStats"]))


if __name__ == "__main__":
    unittest.main()
