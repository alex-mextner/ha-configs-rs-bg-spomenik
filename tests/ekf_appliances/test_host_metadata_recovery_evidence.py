"""Preserve unfinished metadata evidence without keeping inactive imports at 5 s."""

# This repository intentionally uses nonpackage unittest fixtures and assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import copy
import json
import runpy
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

JsonObject = dict[str, Any]


class MetadataRecoveryEvidenceTests(unittest.TestCase):
    """Exercise actual refresh, registration and discard against the native model."""

    fixture_type: ClassVar[Any]
    epoch: ClassVar[str]
    restarted_epoch: ClassVar[str]

    @classmethod
    def setUpClass(cls) -> None:
        fixture = runpy.run_path(
            str(Path(__file__).with_name("test_host_kodi_queue_boundaries_v6.py"))
        )
        cls.fixture_type = fixture["QueueBoundaryTests"]
        cls.fixture_type.setUpClass()
        cls.epoch = fixture["EPOCH"]
        cls.restarted_epoch = fixture["RESTARTED_EPOCH"]

    def setUp(self) -> None:
        self.fixture = self.fixture_type("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.media = self.fixture.media

    def register_new(
        self, controller: Any, row: JsonObject, native_id: int, *, start: bool
    ) -> None:
        row.update(
            id=native_id,
            _daemon_epoch=self.restarted_epoch,
            _rpc_session=f"new-add-{native_id}",
        )
        controller.register_source(
            {
                "hash": row["hashString"],
                "managed_queue": True,
                "start_after_setup": start,
                "creation_instance": {
                    "id": native_id,
                    "daemon_epoch": self.restarted_epoch,
                },
            }
        )

    def test_new_generation_retains_original_receipt_without_cleanup_authority(
        self,
    ) -> None:
        controller, row, calls = self.fixture.fetching()
        digest = row["hashString"]
        record = controller.catalog.state["torrents"][digest]
        original = copy.deepcopy(record["metadata_fetch"])
        self.register_new(controller, row, 27, start=False)
        controller.refresh(scan=False)
        record = controller.catalog.state["torrents"][digest]
        self.assertEqual(calls, [])
        self.assertNotIn("metadata_fetch", record)
        self.assertEqual(record.get("metadata_recovery"), [original])
        self.assertEqual(
            (original["native_id"], original["daemon_epoch"]), (7, self.epoch)
        )
        self.assertEqual(
            (original["download_limit"], original["download_limited"]), (77, False)
        )
        self.assertEqual((row["downloadLimit"], row["downloadLimited"]), (1, True))
        saved = json.loads(controller.catalog.path.read_text())
        self.assertEqual(saved["torrents"][digest]["metadata_recovery"], [original])
        controller.refresh(scan=False)
        self.assertEqual(calls, [])
        self.assertEqual(record["metadata_recovery"], [original])

    def test_multiple_generations_preserve_distinct_receipts_and_exact_dedup(
        self,
    ) -> None:
        controller, row, calls = self.fixture.fetching()
        digest = row["hashString"]
        record = controller.catalog.state["torrents"][digest]
        first = copy.deepcopy(record["metadata_fetch"])
        row.update(status=0, downloadLimit=93, downloadLimited=True)
        self.register_new(controller, row, 27, start=True)
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "metadata_pending")
        record = controller.catalog.state["torrents"][digest]
        second = copy.deepcopy(record["metadata_fetch"])
        self.assertEqual(second["native_id"], 27)
        self.assertEqual(second["download_limit"], 93)
        self.assertIs(second["download_limited"], expr2=True)
        self.assertNotEqual(first["queue_generation"], second["queue_generation"])
        self.assertEqual(
            [method for method, _arguments in calls],
            ["torrent-set", "torrent-start"],
        )
        calls.clear()
        self.register_new(controller, row, 28, start=False)
        controller.refresh(scan=False)
        record = controller.catalog.state["torrents"][digest]
        self.assertEqual(record.get("metadata_recovery"), [first, second])
        self.assertNotIn("metadata_fetch", record)
        self.assertEqual(calls, [])
        record["metadata_fetch"] = copy.deepcopy(first)
        controller._discard_metadata(digest, record)
        self.assertEqual(record["metadata_recovery"], [first, second])
        saved = json.loads(controller.catalog.path.read_text())
        self.assertEqual(
            saved["torrents"][digest]["metadata_recovery"], [first, second]
        )
        self.assertEqual(calls, [])

    def test_original_creation_retry_after_unverified_restart_still_fails_closed(
        self,
    ) -> None:
        controller, row, calls = self.fixture.fetching()
        digest = row["hashString"]
        record = controller.catalog.state["torrents"][digest]
        original = copy.deepcopy(record["metadata_fetch"])
        state_before = copy.deepcopy(controller.catalog.state)
        saved_before = controller.catalog.path.read_bytes()
        row.update(
            id=27,
            _daemon_epoch=self.restarted_epoch,
            _rpc_session="unverified-restart",
        )
        registration_error = ""
        try:
            controller.register_source(
                {
                    "hash": digest,
                    "managed_queue": True,
                    "start_after_setup": False,
                    "creation_instance": {"id": 7, "daemon_epoch": self.epoch},
                }
            )
        except self.media.MediaError as exc:
            registration_error = str(exc)
        self.assertEqual(registration_error, "source_registration_unverified")
        self.assertEqual(controller.catalog.state, state_before)
        self.assertEqual(controller.catalog.path.read_bytes(), saved_before)
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "guard_retry_pending")
        self.assertEqual(record["metadata_fetch"], original)
        self.assertNotIn("metadata_recovery", record)
        self.assertEqual(calls, [])
        self.assertEqual((row["downloadLimit"], row["downloadLimited"]), (1, True))

    def test_removed_magnet_retains_evidence_without_reimporting_at_five_seconds(
        self,
    ) -> None:
        controller, row, calls = self.fixture.fetching()
        record = controller.catalog.state["torrents"][row["hashString"]]
        original = copy.deepcopy(record["metadata_fetch"])
        controller.torrents = list
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"], [])
        self.assertEqual(record["metadata_fetch"], original)
        self.assertEqual(calls, [])
        controller.wake.clear()
        controller.kodi_running = lambda: True
        with (
            patch.object(controller, "import_library") as import_library,
            patch.object(controller, "capture"),
            patch.object(controller, "index_pending"),
            patch.object(self.media.time, "monotonic", return_value=105),
        ):
            due = controller._refresh_due(100)
            self.assertFalse(due)
            self.assertTrue(controller._poll_library(imported=True, due=due))
            import_library.assert_not_called()
        with patch.object(self.media.time, "monotonic", return_value=130):
            self.assertTrue(controller._refresh_due(100))
        controller.wake.set()
        with patch.object(self.media.time, "monotonic", return_value=101):
            self.assertTrue(controller._refresh_due(100))
        self.assertEqual(record["metadata_fetch"], original)

    def test_unverified_fetch_uses_slow_cadence_but_active_fetch_stays_fast(
        self,
    ) -> None:
        controller, row, calls = self.fixture.fetching()
        record = controller.catalog.state["torrents"][row["hashString"]]
        original = copy.deepcopy(record["metadata_fetch"])
        controller.wake.clear()
        with patch.object(self.media.time, "monotonic", return_value=105):
            self.assertTrue(controller._refresh_due(100))
        row.update(
            id=27,
            _daemon_epoch=self.restarted_epoch,
            _rpc_session="unverified-restart",
        )
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "guard_retry_pending")
        self.assertEqual(record["metadata_fetch"], original)
        self.assertEqual(calls, [])
        with patch.object(self.media.time, "monotonic", return_value=105):
            self.assertFalse(controller._refresh_due(100))
        with patch.object(self.media.time, "monotonic", return_value=130):
            self.assertTrue(controller._refresh_due(100))
        self.assertEqual((row["downloadLimit"], row["downloadLimited"]), (1, True))

    def test_existing_genuine_readd_never_inherits_cleanup_permission(self) -> None:
        self.fixture.test_new_creation_generation_does_not_inherit_old_metadata_cleanup()

    def test_existing_original_metainfo_witness_still_allows_restart_cleanup(
        self,
    ) -> None:
        self.fixture.test_original_metainfo_witness_allows_bounded_restart_cleanup_on_close()


if __name__ == "__main__":
    unittest.main()
