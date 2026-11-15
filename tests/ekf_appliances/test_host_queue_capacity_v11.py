"""Reconcile native queue capacity before and after every managed refill."""

# Preserve the repository's nonpackage unittest discovery and assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import copy
import json
import runpy
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

JsonObject = dict[str, Any]
FIXTURES = runpy.run_path(str(Path(__file__).with_name("test_host_fresh_wanted_v7.py")))


class QueueCapacityTests(FIXTURES["FreshWantedTests"]):
    """Use real refresh orchestration with independent native snapshots."""

    def _running_refill(self) -> None:
        self.first["status"] = 4
        for stats in self.first["fileStats"]:
            stats["wanted"] = False
        self.controller.catalog.ingest(copy.deepcopy(self.rows), now=100)
        for row in self.rows:
            digest = row["hashString"]
            self.controller.catalog.state["torrents"][digest]["queue_initialized"] = (
                True
            )
            self.controller.catalog.state["sources"][digest]["start_after_setup"] = (
                False
            )
        self.controller.catalog.save()

    def test_refill_owner_expansion_is_checked_before_file_selection(self) -> None:
        """Do not add a stale ten-file batch to a newly selected twenty-file set."""
        self.env.payload_files(self.first, 30)
        self._running_refill()
        self.env.free = 25 * 1024
        original_plan = self.controller.catalog.queue_plan
        planned = []

        def expand_after_plan(torrent: JsonObject, *, free_bytes: int) -> JsonObject:
            result = original_plan(torrent, free_bytes=free_bytes)
            if result["status"] == "plan":
                planned.append(result["required_bytes"])
                for stats in self.first["fileStats"][10:]:
                    stats["wanted"] = True
            return result

        with patch.object(
            self.controller.catalog, "queue_plan", side_effect=expand_after_plan
        ):
            plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(planned, [10 * 1024])
        self.assertEqual(plan["status"], "low_disk")
        self.assertEqual(plan["required_bytes"], 31 * 1024)
        self.assertEqual(plan["free_bytes"], 25 * 1024)
        self.assertIs(plan["paused"], expr2=True)
        self.assertEqual(self._first_methods(), ["torrent-stop"])
        self.assertEqual(self.first["status"], 0)
        self.assertTrue(all(stat["wanted"] for stat in self.first["fileStats"][10:]))
        self.assertFalse(any(stat["wanted"] for stat in self.first["fileStats"][:10]))

    def test_refill_reserves_peer_resumed_during_file_selection(self) -> None:
        """Pause the refill when its post-SET snapshot reveals a running peer."""
        peer = self._second()
        self._running_refill()
        self.env.free = 25 * 1024

        def resume_peer(_row: JsonObject) -> None:
            peer["status"] = 4

        with patch.object(self, "_after_set", side_effect=resume_peer):
            plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "low_disk")
        self.assertEqual(plan["required_bytes"], 11 * 1024)
        self.assertEqual(plan["free_bytes"], 5 * 1024)
        self.assertIs(plan["paused"], expr2=True)
        self.assertEqual(self._first_methods(), ["torrent-set", "torrent-stop"])
        self.assertEqual(self.first["status"], 0)
        self.assertEqual(peer["status"], 4)
        self.assertFalse(
            any(digest == peer["hashString"] for digest, _, _ in self.calls)
        )

    def test_refill_checks_space_consumed_during_file_selection(self) -> None:
        """Read actual free space again after a previously affordable SET."""
        self._running_refill()
        self.mode = "low-disk-running"
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "low_disk")
        self.assertEqual(plan["free_bytes"], 5 * 1024)
        self.assertEqual(plan["required_bytes"], 11 * 1024)
        self.assertIs(plan["paused"], expr2=True)
        self.assertEqual(self._first_methods(), ["torrent-set", "torrent-stop"])

    def test_emergency_guard_reserves_peers_before_ingestion_failure(self) -> None:
        """One fitting peer remains running even when the catalogue cannot ingest."""
        self.env.payload_files(self.first, 10)
        self.first["status"] = 4
        peer = self._second()
        peer["status"] = 4
        self.env.free = 15 * 1024
        with patch.object(
            self.controller.catalog,
            "ingest",
            side_effect=OSError("fixture_ingestion_unavailable"),
        ):
            result = self.controller.refresh(scan=False)
        self.assertEqual(result["catalogue"], "unavailable")
        self.assertEqual(self.first["status"], 0)
        self.assertEqual(peer["status"], 4)
        self.assertEqual(
            [(digest, method) for digest, method, _ in self.calls],
            [(self.first["hashString"], "torrent-stop")],
        )
        saved = json.loads(self.controller.catalog.path.read_text())
        self.assertIs(
            saved["sources"][self.first["hashString"]]["start_after_setup"], expr2=False
        )

    def test_lost_disk_stop_reply_cannot_retain_restart_permission(self) -> None:
        """A stop applied by native Transmission cannot later grant automatic START."""
        self.first["status"] = 4
        self.env.free = 0
        original = self._mutate
        permissions_at_dispatch = []

        def lose_stop(
            method: str, arguments: JsonObject, current: JsonObject
        ) -> JsonObject:
            saved = json.loads(self.controller.catalog.path.read_text())
            permissions_at_dispatch.append(
                saved["sources"][self.first["hashString"]]["start_after_setup"]
            )
            result = original(method, arguments, current)
            if method == "torrent-stop":
                message = "fixture_stop_applied_reply_lost"
                raise OSError(message)
            return result

        self.controller.torrent_rpc_bound = lose_stop
        plan = self._refresh()[self.first["hashString"]]
        self.assertEqual(plan["status"], "guard_retry_pending")
        self.assertEqual(self.first["status"], 0)
        self.assertEqual(permissions_at_dispatch, [False])
        saved = json.loads(self.controller.catalog.path.read_text())
        self.assertIs(
            saved["sources"][self.first["hashString"]]["start_after_setup"], expr2=False
        )
        self.calls.clear()
        self.controller.torrent_rpc_bound = self._mutate
        self.env.free = 64 * 1024
        self._refresh()
        self.assertEqual(self.first["status"], 0)
        self.assertNotIn("torrent-start", self._first_methods())

    def test_emergency_stop_still_runs_when_cancellation_save_fails(self) -> None:
        """A full catalogue filesystem must not suppress the native emergency STOP."""
        self.first["status"] = 4
        self.env.free = 0
        with patch.object(
            self.controller.catalog, "save", side_effect=OSError("fixture_disk_full")
        ):
            self.controller.refresh(scan=False)
        self.assertEqual(self.first["status"], 0)
        self.assertEqual(self._first_methods(), ["torrent-stop"])
        self.assertFalse(
            self.controller.catalog.state["sources"][self.first["hashString"]][
                "start_after_setup"
            ]
        )

    def _removed_fetch(
        self, *, unavailable: bool
    ) -> tuple[JsonObject, JsonObject, list[int]]:
        self.env.free = 64 * 1024**2
        self.controller, self.first, _calls = self.env.fetching()
        self.rows = [self.first]
        self.calls = []
        self.controller.torrent_rpc_bound = self._mutate
        self.env.payload_files(self.first, 20)
        peer = self._second()
        self.env.payload_files(peer, 10)
        peer["status"] = 4
        self.controller.catalog.ingest(copy.deepcopy(self.rows), now=100)
        self.controller.catalog.state["torrents"][peer["hashString"]][
            "queue_initialized"
        ] = True
        self.controller.catalog.state["sources"][peer["hashString"]][
            "start_after_setup"
        ] = False
        record = self.controller.catalog.state["torrents"][self.first["hashString"]]
        record["metadata_fetch"]["deadline"] = 0
        receipt = copy.deepcopy(record["metadata_fetch"])
        self.controller.catalog.save()
        self.env.free = 25 * 1024
        reads = []

        def remove_after_snapshot() -> list[JsonObject]:
            reads.append(len(reads) + 1)
            if len(reads) == 1:
                snapshot = copy.deepcopy(self.rows)
                self.rows[:] = [peer]
                return snapshot
            if unavailable and len(reads) >= 3:
                message = "fixture_reconciliation_unavailable"
                raise OSError(message)
            return copy.deepcopy(self.rows)

        self.controller.torrents = remove_after_snapshot
        return peer, receipt, reads

    def test_removed_fetch_does_not_reserve_missing_payload_against_peer(self) -> None:
        """Removing a metadata torrent releases its stale shared reservation."""
        peer, receipt, reads = self._removed_fetch(unavailable=False)
        plans = self._refresh()
        self.assertGreaterEqual(len(reads), 3)
        self.assertEqual(
            plans[self.first["hashString"]]["status"], "metadata_superseded"
        )
        self.assertEqual(plans[peer["hashString"]]["status"], "pending")
        self.assertEqual(peer["status"], 4)
        self.assertEqual(self.calls, [])
        record = self.controller.catalog.state["torrents"][self.first["hashString"]]
        self.assertNotIn("metadata_fetch", record)
        self.assertEqual(record["metadata_recovery"], [receipt])
        self.assertFalse(self.controller.queue_snapshot_uncertain)

    def test_removed_fetch_with_unavailable_reconciliation_defers_peer_guard(
        self,
    ) -> None:
        """An unverified reservation cannot stop a healthy peer."""
        peer, receipt, reads = self._removed_fetch(unavailable=True)
        result = self.controller.refresh(scan=False)
        self.assertGreaterEqual(len(reads), 3)
        self.assertTrue(result["queue_refresh_pending"])
        self.assertEqual(peer["status"], 4)
        self.assertEqual(self.calls, [])
        record = self.controller.catalog.state["torrents"][self.first["hashString"]]
        self.assertEqual(record["metadata_recovery"], [receipt])


if __name__ == "__main__":
    unittest.main()
