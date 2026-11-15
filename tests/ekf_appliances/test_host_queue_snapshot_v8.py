"""Keep native peer budgets and explicit initial start intent coherent."""

# Preserve nonpackage discovery and concrete unittest assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import copy
import runpy
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

JsonObject = dict[str, Any]
PRESTART_READ_INDEX = 2
FIXTURES = runpy.run_path(str(Path(__file__).with_name("test_host_fresh_wanted_v7.py")))


class QueueSnapshotTests(FIXTURES["FreshWantedTests"]):
    """Reuse strict instance-bound mutations and real queue orchestration."""

    def _assert_peer_budget(self, *, initially_running: bool) -> None:
        peer = self._second()
        if initially_running:
            peer["status"] = 4
            for index, stats in enumerate(peer["fileStats"]):
                stats["wanted"] = index == 0
        self.env.free = 25 * 1024

        def resume_peer(_row: JsonObject) -> None:
            peer["status"] = 4
            for stats in peer["fileStats"]:
                stats["wanted"] = True

        with patch.object(self, "_after_set", side_effect=resume_peer):
            plans = self._refresh()
        first = plans[self.first["hashString"]]
        self.assertEqual(first["status"], "low_disk")
        self.assertEqual(first["free_bytes"], 5 * 1024)
        self.assertEqual(first["required_bytes"], 11 * 1024)
        self.assertIs(first["paused"], expr2=True)
        self.assertEqual(self.first["status"], 0)
        self.assertEqual(self._first_methods(), ["torrent-set"])
        self.assertFalse(
            self.controller.catalog.state["sources"][self.first["hashString"]][
                "start_after_setup"
            ]
        )

    def test_resumed_peer_is_reserved_from_the_final_native_snapshot(self) -> None:
        """Reject a start that would exceed capacity after another torrent resumes."""
        self._assert_peer_budget(initially_running=False)

    def test_expanded_peer_wanted_set_is_reserved_from_the_same_snapshot(self) -> None:
        """Account for newly wanted peer bytes even when its running state is old."""
        self._assert_peer_budget(initially_running=True)

    def _assert_uncertain_stop(self, *, read_fails: bool) -> None:
        peer = self._second()
        self.first["status"] = peer["status"] = 4
        self.controller.catalog.ingest(copy.deepcopy(self.rows), now=100)
        for row in self.rows:
            digest = row["hashString"]
            self.controller.catalog.state["torrents"][digest]["queue_initialized"] = (
                True
            )
            self.controller.catalog.state["sources"][digest]["start_after_setup"] = (
                False
            )
        self.env.free = 25 * 1024
        state = {"lost": False, "reads": 0}
        original_mutate, original_read = self._mutate, self._snapshots

        def mutate(
            method: str, arguments: JsonObject, current: JsonObject
        ) -> JsonObject:
            result = original_mutate(method, arguments, current)
            if (
                method == "torrent-stop"
                and current["hashString"] == self.first["hashString"]
            ):
                state["lost"] = True
                message = "fixture_stop_applied_reply_lost"
                raise OSError(message)
            return result

        def read() -> list[JsonObject]:
            if state["lost"]:
                state["reads"] += 1
                if read_fails:
                    message = "fixture_reconciliation_read_unavailable"
                    raise OSError(message)
            return original_read()

        self.controller.torrent_rpc_bound = mutate
        self.controller.torrents = read
        plans = self._refresh()
        self.assertEqual(self.first["status"], 0)
        self.assertEqual(peer["status"], 4)
        self.assertEqual(
            [(digest, method) for digest, method, _arguments in self.calls],
            [(self.first["hashString"], "torrent-stop")],
        )
        self.assertGreaterEqual(state["reads"], 1)
        self.assertEqual(
            plans[self.first["hashString"]]["status"], "guard_retry_pending"
        )
        if read_fails:
            self.assertNotIn(peer["hashString"], plans)
            self.assertTrue(self.controller.queue_snapshot_uncertain)
        else:
            self.assertFalse(self.controller.queue_snapshot_uncertain)
            self.assertEqual(plans[peer["hashString"]]["status"], "pending")

    def test_applied_stop_with_lost_reply_refreshes_before_budgeting_peer(self) -> None:
        """Leave a fitting peer running after the original stop actually applied."""
        self._assert_uncertain_stop(read_fails=False)

    def test_unavailable_reconciliation_defers_remaining_guard_decisions(self) -> None:
        """Do not make another budget decision from an uncertain snapshot."""
        self._assert_uncertain_stop(read_fails=True)

    def _complete_first(self) -> None:
        self.first["files"] = self.first["files"][:3]
        self.first["fileStats"] = self.first["fileStats"][:3]
        self.first["doneDate"] = 100
        for entry, stats in zip(
            self.first["files"], self.first["fileStats"], strict=True
        ):
            path = Path(self.first["downloadDir"]) / entry["name"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * entry["length"])
            entry["bytesCompleted"] = stats["bytesCompleted"] = entry["length"]

    def test_completed_initial_series_consumes_explicit_start_without_empty_set(
        self,
    ) -> None:
        """Initialize and seed an explicitly started series with complete local files."""
        self._complete_first()
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "queued")
        self.assertEqual(self._first_methods(), ["torrent-start"])
        self.assertEqual(self.first["status"], 4)
        record = self.controller.catalog.state["torrents"][self.first["hashString"]]
        self.assertTrue(record["queue_initialized"])
        self.assertEqual(record["initial_start"], "started")
        self.assertFalse(
            self.controller.catalog.state["sources"][self.first["hashString"]][
                "start_after_setup"
            ]
        )
        self.calls.clear()
        self._refresh()
        self.assertEqual(self.calls, [])

    def test_completed_initial_series_preserves_explicit_paused_intent(self) -> None:
        """Empty selection does not grant an absent start permission."""
        self._complete_first()
        self.controller.catalog.state["sources"][self.first["hashString"]][
            "start_after_setup"
        ] = False
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "queued")
        self.assertIs(plan["paused"], expr2=True)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.first["status"], 0)
        self.assertTrue(
            self.controller.catalog.state["torrents"][self.first["hashString"]][
                "queue_initialized"
            ]
        )

    def test_completed_initial_series_keeps_an_observed_owner_pause(self) -> None:
        """Keep the final native status recheck even without a SET operation."""
        self._complete_first()
        self.first["status"] = 4
        original = self._snapshots
        reads = []

        def pause_before_start() -> list[JsonObject]:
            if len(reads) == PRESTART_READ_INDEX:
                record = self.controller.catalog.state["torrents"][
                    self.first["hashString"]
                ]
                self.assertEqual(record["initial_start"], "pending")
                self.first["status"] = 0
            reads.append(self.first["status"])
            return original()

        self.controller.torrents = pause_before_start
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(reads, [4, 4, 0])
        self.assertEqual(plan["status"], "setup_cancelled")
        self.assertIs(plan["paused"], expr2=True)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.first["status"], 0)
        self.assertFalse(
            self.controller.catalog.state["sources"][self.first["hashString"]][
                "start_after_setup"
            ]
        )

    def test_completed_initial_series_cannot_start_a_replacement_instance(self) -> None:
        """Retain creation identity checks for an empty-selection initial start."""
        self._complete_first()
        original = self._snapshots
        reads = []

        def replace_before_start() -> list[JsonObject]:
            if len(reads) >= PRESTART_READ_INDEX:
                self.first.update(
                    id=27,
                    _daemon_epoch=FIXTURES["FIXTURES"]["RESTARTED_EPOCH"],
                    _rpc_session="replacement-session",
                )
            reads.append(True)
            return original()

        self.controller.torrents = replace_before_start
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "setup_cancelled")
        self.assertIs(plan["state_unknown"], expr2=True)
        self.assertNotIn("paused", plan)
        self.assertEqual(self.calls, [])
        self.assertTrue(self.controller.queue_snapshot_uncertain)


if __name__ == "__main__":
    unittest.main()
