"""Recover an interrupted metadata-limit restoration only for its proved instance."""

# Preserve nonpackage unittest discovery and concrete assertions.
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
FIXTURES = runpy.run_path(
    str(Path(__file__).with_name("test_host_kodi_queue_boundaries_v6.py"))
)


class MetadataRestorationTests(unittest.TestCase):
    """Drive actual queue orchestration with a lost native restoration response."""

    @classmethod
    def setUpClass(cls) -> None:
        FIXTURES["QueueBoundaryTests"].setUpClass()

    def setUp(self) -> None:
        self.env = FIXTURES["QueueBoundaryTests"](methodName="runTest")
        self.env.setUp()
        self.addCleanup(self.env.doCleanups)

    def _lost_restore(
        self, *, applied: bool
    ) -> tuple[Any, JsonObject, list[Any], Any, list[Any]]:
        controller, row, calls = self.env.fetching(witness=True)
        record = controller.catalog.state["torrents"][row["hashString"]]
        record["metadata_fetch"]["deadline"] = 0
        controller.catalog.save()
        original = controller.torrent_rpc_bound
        persisted = []

        def mutate(
            method: str, arguments: JsonObject, current: JsonObject
        ) -> JsonObject:
            if method == "torrent-set" and arguments.get("downloadLimit") == 77:
                disk = json.loads(controller.catalog.path.read_text())
                persisted.append(
                    disk["torrents"][row["hashString"]]["metadata_fetch"].get(
                        "restore_started"
                    )
                )
                if applied:
                    original(method, arguments, current)
                else:
                    calls.append((method, copy.deepcopy(arguments)))
                message = "fixture_restoration_response_lost"
                raise OSError(message)
            return original(method, arguments, current)

        controller.torrent_rpc_bound = mutate
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "guard_retry_pending")
        self.assertEqual(row["status"], 0)
        self.assertEqual(record["metadata_fetch"]["phase"], "fetching")
        return controller, row, calls, original, persisted

    def _restart(self, old: Any, row: JsonObject, original: Any) -> Any:
        row.update(
            id=27,
            _daemon_epoch=FIXTURES["RESTARTED_EPOCH"],
            _rpc_session="fixture-restarted",
        )
        catalog = self.env.media.MediaCatalog(
            old.catalog.directory,
            old.catalog.library,
            old.catalog.torrent_directory,
            minimum_size=1,
            reserve_bytes=1024,
        )
        return self.env.media.MediaController(
            catalog,
            self.env.media.MediaServices(
                old.rpc,
                old.torrent_rpc,
                old.torrents,
                old.kodi_running,
                old.audit,
                original,
            ),
        )

    def _assert_recovered(self, *, applied: bool) -> None:
        old, row, calls, original, persisted = self._lost_restore(applied=applied)
        self.assertEqual(
            (row["downloadLimit"], row["downloadLimited"]),
            (77, False) if applied else (1, True),
        )
        controller = self._restart(old, row, original)
        calls.clear()
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "metadata_timeout")
        self.assertEqual(persisted, [True])
        record = controller.catalog.state["torrents"][row["hashString"]]
        self.assertEqual(record["metadata_fetch"]["phase"], "timeout")
        self.assertEqual((row["downloadLimit"], row["downloadLimited"]), (77, False))
        self.assertEqual(row["status"], 0)
        self.assertFalse(
            controller.catalog.state["sources"][row["hashString"]]["start_after_setup"]
        )
        self.assertFalse(any(method == "torrent-start" for method, _args in calls))
        calls.clear()
        repeated = controller.refresh(scan=False)
        self.assertEqual(repeated["queue"][0]["status"], "metadata_timeout")
        self.assertEqual(calls, [])

    def test_applied_restoration_with_lost_reply_recovers_after_restart(self) -> None:
        self._assert_recovered(applied=True)

    def test_unapplied_restoration_with_lost_reply_recovers_after_restart(self) -> None:
        self._assert_recovered(applied=False)

    def test_restored_limits_do_not_authorize_a_replacement_metainfo(self) -> None:
        old, row, calls, original, _persisted = self._lost_restore(applied=True)
        metainfo = Path(row["torrentFile"])
        replacement = metainfo.with_suffix(".replacement")
        replacement.write_bytes(metainfo.read_bytes())
        replacement.replace(metainfo)
        controller = self._restart(old, row, original)
        calls.clear()
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "guard_retry_pending")
        self.assertEqual(calls, [])
        fetch = controller.catalog.state["torrents"][row["hashString"]][
            "metadata_fetch"
        ]
        self.assertEqual(
            (fetch["native_id"], fetch["daemon_epoch"]), (7, FIXTURES["EPOCH"])
        )
        self.assertEqual((row["downloadLimit"], row["downloadLimited"]), (77, False))

    def test_failed_intent_persistence_leaves_the_torrent_paused_and_capped(
        self,
    ) -> None:
        controller, row, calls = self.env.fetching(witness=True)
        record = controller.catalog.state["torrents"][row["hashString"]]
        record["metadata_fetch"]["deadline"] = 0
        controller.catalog.save()
        with patch.object(
            controller.catalog, "save", side_effect=OSError("fixture_disk_full")
        ):
            result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "guard_retry_pending")
        self.assertEqual(calls, [("torrent-stop", {"ids": [7]})])
        self.assertEqual(row["status"], 0)
        self.assertEqual((row["downloadLimit"], row["downloadLimited"]), (1, True))
        disk = json.loads(controller.catalog.path.read_text())
        self.assertNotIn(
            "restore_started", disk["torrents"][row["hashString"]]["metadata_fetch"]
        )

    def test_original_limits_without_restore_intent_cannot_authorize_restart(
        self,
    ) -> None:
        old, row, calls = self.env.fetching(witness=True)
        old.catalog.state["torrents"][row["hashString"]]["metadata_fetch"][
            "deadline"
        ] = 0
        old.catalog.save()
        row.update(downloadLimit=77, downloadLimited=False)
        controller = self._restart(old, row, old.torrent_rpc_bound)
        calls.clear()
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "guard_retry_pending")
        self.assertEqual(calls, [])
        self.assertEqual((row["downloadLimit"], row["downloadLimited"]), (77, False))


if __name__ == "__main__":
    unittest.main()
