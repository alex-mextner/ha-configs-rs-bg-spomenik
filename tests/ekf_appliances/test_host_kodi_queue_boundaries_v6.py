"""Queue stop intent and metadata recovery require the original torrent instance."""

# Keep the existing nonpackage unittest harness and concrete assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"
RESTARTED_EPOCH = "00000000-0000-0000-0000-000000000001:900:2000"
JsonObject = dict[str, Any]


class QueueBoundaryTests(unittest.TestCase):
    """Run real queue orchestration against a strict temporary Transmission model."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "queue_boundaries_v6", ROOT / "scripts/host/ha_kodi_media.py"
        )
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-queue-boundary-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.counter = 0
        self.free = 1024**3
        capacity = patch.object(
            self.media._torrent_module.shutil,
            "disk_usage",
            side_effect=lambda _path: SimpleNamespace(free=self.free),
        )
        capacity.start()
        self.addCleanup(capacity.stop)

    @staticmethod
    def payload_files(row: JsonObject, episodes: int) -> None:
        """Make newly learned metadata visible without changing creation identity."""
        row["files"] = [
            {
                "name": f"Show.S01/Show.S01E{index + 1:02d}.mkv",
                "length": 1024,
                "bytesCompleted": 0,
            }
            for index in range(episodes)
        ]
        row["fileStats"] = [
            {"wanted": True, "bytesCompleted": 0} for _index in range(episodes)
        ]

    def build(
        self, *, episodes: int = 0, witness: bool = False
    ) -> tuple[Any, JsonObject, list[Any]]:
        self.counter += 1
        directory = self.base / str(self.counter)
        download, archive = directory / "downloads", directory / "transmission"
        download.mkdir(parents=True)
        archive.mkdir()
        catalog = self.media.MediaCatalog(
            directory / "state",
            directory / "library",
            archive,
            minimum_size=1,
            reserve_bytes=1024,
        )
        row = {
            "id": 7,
            "hashString": "a" * 40,
            "name": "Show.S01",
            "downloadDir": str(download),
            "status": 4 if episodes else 0,
            "addedDate": 10,
            "doneDate": 0,
            "downloadLimit": 77,
            "downloadLimited": False,
            "_daemon_epoch": EPOCH,
            "_rpc_session": "fixture-session",
        }
        self.payload_files(row, episodes)
        if witness:
            info = (
                b"d6:lengthi1024e4:name4:Show12:piece lengthi16384e6:pieces20:"
                + b"x" * 20
                + b"e"
            )
            row["hashString"] = hashlib.sha1(info, usedforsecurity=False).hexdigest()
            path = archive / (row["hashString"] + ".torrent")
            path.write_bytes(b"d4:info" + info + b"e")
            row["torrentFile"] = str(path)
        catalog.register_source(
            {
                "hash": row["hashString"],
                "media_type": "series",
                "managed_queue": True,
                "start_after_setup": True,
                "creation_instance": {"id": row["id"], "daemon_epoch": EPOCH},
            }
        )
        calls = []

        def mutate(
            method: str, arguments: JsonObject, current: JsonObject
        ) -> JsonObject:
            self.assertEqual(arguments["ids"], [row["id"]])
            self.assertEqual(current["_daemon_epoch"], row["_daemon_epoch"])
            self.assertEqual(current["_rpc_session"], row["_rpc_session"])
            self.assertIn(method, {"torrent-stop", "torrent-start", "torrent-set"})
            calls.append((method, copy.deepcopy(arguments)))
            if method == "torrent-stop":
                row["status"] = 0
            elif method == "torrent-start":
                row["status"] = 4
            else:
                for field in ("downloadLimit", "downloadLimited"):
                    if field in arguments:
                        row[field] = arguments[field]
                for field, wanted in (
                    ("files-wanted", True),
                    ("files-unwanted", False),
                ):
                    for index in arguments.get(field, []):
                        row["fileStats"][index]["wanted"] = wanted
            return {}

        controller = self.media.MediaController(
            catalog,
            self.media.MediaServices(
                lambda *_args: {},
                Mock(side_effect=AssertionError("unbound mutation")),
                lambda: copy.deepcopy([row]),
                lambda: False,
                lambda *_args, **_kwargs: None,
                mutate,
            ),
        )
        return controller, row, calls

    def fetching(self, *, witness: bool = False) -> tuple[Any, JsonObject, list[Any]]:
        controller, row, calls = self.build(witness=witness)
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "metadata_pending")
        self.assertEqual(row["status"], 4)
        self.assertEqual((row["downloadLimit"], row["downloadLimited"]), (1, True))
        calls.clear()
        return controller, row, calls

    def test_failed_metadata_manually_resumed_payload_uses_actual_wanted_budget(
        self,
    ) -> None:
        for outcome in ("timeout", "cancelled", "interrupted"):
            with self.subTest(outcome=outcome):
                self.free = 1024**3
                controller, row, calls = self.fetching()
                record = controller.catalog.state["torrents"][row["hashString"]]
                if outcome == "timeout":
                    record["metadata_fetch"]["deadline"] = 0
                elif outcome == "cancelled":
                    row["status"] = 0
                else:
                    record["metadata_fetch"]["phase"] = "arming"
                controller.refresh(scan=False)
                self.assertEqual(record["metadata_fetch"]["phase"], outcome)
                self.assertFalse(record.get("queue_initialized"))
                row["status"] = 4
                self.payload_files(row, 20)
                calls.clear()
                self.free = 15 * 1024
                result = controller.refresh(scan=False)
                self.assertEqual(row["status"], 0)
                self.assertEqual(calls, [("torrent-stop", {"ids": [7]})])
                self.assertEqual(result["queue"][0]["status"], "low_disk")

    def test_emergency_disk_stop_withdraws_start_permission_durably(self) -> None:
        controller, row, calls = self.build(episodes=20)
        self.free = 0
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "low_disk")
        self.assertEqual(row["status"], 0)
        saved = json.loads(controller.catalog.path.read_text())
        self.assertIs(
            saved["sources"][row["hashString"]]["start_after_setup"], expr2=False
        )
        calls.clear()
        self.free = 1024**3
        controller.refresh(scan=False)
        self.assertEqual(row["status"], 0)
        self.assertFalse(any(method == "torrent-start" for method, _args in calls))

    def test_planned_disk_stop_withdraws_start_permission_durably(self) -> None:
        controller, row, calls = self.build(episodes=20)
        controller.catalog.ingest([row], now=100)
        self.free = 8 * 1024
        plan = controller._queue_one(row, [row])
        self.assertEqual(plan["status"], "low_disk")
        self.assertTrue(plan["paused"])
        self.assertEqual(row["status"], 0)
        saved = json.loads(controller.catalog.path.read_text())
        self.assertIs(
            saved["sources"][row["hashString"]]["start_after_setup"], expr2=False
        )
        calls.clear()
        self.free = 1024**3
        controller.refresh(scan=False)
        self.assertEqual(row["status"], 0)
        self.assertFalse(any(method == "torrent-start" for method, _args in calls))

    def test_same_second_replacement_after_restart_cannot_receive_cleanup(self) -> None:
        for witness in (False, True):
            with self.subTest(witness=witness):
                controller, row, calls = self.fetching(witness=witness)
                record = controller.catalog.state["torrents"][row["hashString"]]
                fetch = record["metadata_fetch"]
                claim = copy.deepcopy(
                    controller.catalog.state["sources"][row["hashString"]][
                        "queue_instance"
                    ]
                )
                if witness:
                    original = Path(row["torrentFile"])
                    replacement = original.with_suffix(".replacement")
                    replacement.write_bytes(original.read_bytes())
                    replacement.replace(original)
                row.update(
                    id=27,
                    _daemon_epoch=RESTARTED_EPOCH,
                    _rpc_session="replacement-session",
                )
                fetch["deadline"] = 0
                result = controller.refresh(scan=False)
                controller.close()
                self.assertEqual(calls, [])
                self.assertEqual(row["status"], 4)
                self.assertEqual(
                    (row["downloadLimit"], row["downloadLimited"]), (1, True)
                )
                self.assertEqual(
                    (fetch["native_id"], fetch["daemon_epoch"]), (7, EPOCH)
                )
                self.assertEqual(
                    controller.catalog.state["sources"][row["hashString"]][
                        "queue_instance"
                    ],
                    claim,
                )
                self.assertEqual(result["queue"][0]["status"], "guard_retry_pending")
                self.assertEqual(controller.last_error, "metadata_cleanup_pending")

    def test_original_metainfo_witness_allows_bounded_restart_cleanup_on_close(
        self,
    ) -> None:
        controller, row, calls = self.fetching(witness=True)
        row.update(
            id=27, _daemon_epoch=RESTARTED_EPOCH, _rpc_session="restarted-session"
        )
        controller.close()
        self.assertEqual(row["status"], 0)
        self.assertEqual((row["downloadLimit"], row["downloadLimited"]), (77, False))
        self.assertEqual(
            calls,
            [
                ("torrent-stop", {"ids": [27]}),
                (
                    "torrent-set",
                    {"ids": [27], "downloadLimit": 77, "downloadLimited": False},
                ),
            ],
        )

    def test_original_metainfo_witness_allows_bounded_restart_timeout_cleanup(
        self,
    ) -> None:
        controller, row, calls = self.fetching(witness=True)
        record = controller.catalog.state["torrents"][row["hashString"]]
        record["metadata_fetch"]["deadline"] = 0
        row.update(
            id=27, _daemon_epoch=RESTARTED_EPOCH, _rpc_session="restarted-session"
        )
        result = controller.refresh(scan=False)
        self.assertEqual(result["queue"][0]["status"], "metadata_timeout")
        self.assertEqual(row["status"], 0)
        self.assertEqual((row["downloadLimit"], row["downloadLimited"]), (77, False))
        self.assertEqual(
            [arguments["ids"] for _method, arguments in calls], [[27], [27]]
        )

    def test_changed_owner_limit_is_not_restored_after_restart(self) -> None:
        controller, row, calls = self.fetching(witness=True)
        row.update(
            id=27,
            _daemon_epoch=RESTARTED_EPOCH,
            _rpc_session="restarted-session",
            downloadLimit=9,
        )
        controller.close()
        self.assertEqual(calls, [])
        self.assertEqual(row["downloadLimit"], 9)
        self.assertEqual(row["status"], 4)

    def test_new_creation_generation_does_not_inherit_old_metadata_cleanup(
        self,
    ) -> None:
        controller, row, calls = self.fetching(witness=True)
        row.update(id=27, _daemon_epoch=RESTARTED_EPOCH, _rpc_session="new-add-session")
        controller.catalog.register_source(
            {
                "hash": row["hashString"],
                "managed_queue": True,
                "start_after_setup": False,
                "creation_instance": {"id": 27, "daemon_epoch": RESTARTED_EPOCH},
            }
        )
        controller.refresh(scan=False)
        self.assertEqual(calls, [])
        self.assertEqual((row["downloadLimit"], row["downloadLimited"]), (1, True))
        self.assertNotIn(
            "metadata_fetch", controller.catalog.state["torrents"][row["hashString"]]
        )


if __name__ == "__main__":
    unittest.main()
