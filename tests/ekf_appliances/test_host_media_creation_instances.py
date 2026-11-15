"""Original-add authorization, queue recovery and retained media path boundaries."""

# Preserve nonpackage pytest/unittest discovery and real unittest assertions.
# ruff: noqa: PT009, PT027, INP001
from __future__ import annotations

import copy
import errno
import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, NoReturn
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SESSION = "synthetic-original-session"
EPOCH = "00000000-0000-0000-0000-000000000001:700:1000"
NEXT_EPOCH = "00000000-0000-0000-0000-000000000001:701:1100"
DIGEST = "a" * 40
GIB = 1024**3


class SimulatedCrash(BaseException):
    """Stop the fixture at an intentionally interrupted durable transition."""


def load(folder, name) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, folder / "ha-host-actions.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CreationIntentTests(unittest.TestCase):
    """Preserve original add authority and bound each queue/path mutation."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.host = load(ROOT / "scripts/host", "creation_candidate_probe")

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-media-queue-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.metainfo_dir = self.root / "native-torrents"
        self.metainfo_dir.mkdir()
        self.metainfo = self.metainfo_dir / (DIGEST + ".torrent")
        self.metainfo.write_bytes(b"synthetic retained metainfo witness")
        self.catalog = self.host._media_module.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.metainfo_dir,
            minimum_size=1,
            reserve_bytes=1024,
        )
        capacity = patch.object(
            self.host._media_module._torrent_module.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=1024**4),
        )
        self.addCleanup(capacity.stop)
        capacity.start()
        self.current = {
            "id": 7,
            "hashString": DIGEST,
            "name": "Show.S01",
            "downloadDir": str(self.download),
            "addedDate": 100,
            "status": 0,
            "files": [],
            "fileStats": [],
            "metadataPercentComplete": 0,
            "downloadLimited": False,
            "downloadLimit": 77,
            "_rpc_session": SESSION,
            "_daemon_epoch": EPOCH,
            "torrentFile": str(self.metainfo),
        }
        self.actions = []
        self.reads = 0
        self.before_snapshot = None
        self.payload = {
            "hash": DIGEST,
            "media_type": "series",
            "managed_queue": True,
            "start_after_setup": True,
            "creation_instance": {"id": 7, "daemon_epoch": EPOCH},
        }
        services = self.host._media_module.MediaServices(
            self.forbidden,
            self.native,
            self.snapshots,
            lambda: False,
            lambda *_args, **_kwargs: None,
            self.bound,
        )
        self.controller = self.host._media_module.MediaController(
            self.catalog, services
        )

    @staticmethod
    def forbidden(*_args: object, **_kwargs: object) -> NoReturn:
        message = "unexpected Kodi RPC"
        raise AssertionError(message)

    def snapshots(self) -> list[dict[str, Any]]:
        self.reads += 1
        if self.before_snapshot:
            self.before_snapshot(self.reads)
        return [copy.deepcopy(self.current)]

    def native(self, method, arguments, **options: object) -> dict[str, Any]:
        self.assertEqual(options.get("expected_session"), self.current["_rpc_session"])
        self.actions.append({"method": method, "arguments": copy.deepcopy(arguments)})
        self.assertEqual(arguments["ids"], [self.current["id"]])
        if method == "torrent-set":
            for index in arguments.get("files-wanted", []):
                self.current["fileStats"][index]["wanted"] = True
            for index in arguments.get("files-unwanted", []):
                self.current["fileStats"][index]["wanted"] = False
            self.current.update(
                {
                    key: value
                    for key, value in arguments.items()
                    if key in {"downloadLimit", "downloadLimited"}
                }
            )
        elif method == "torrent-start":
            self.current["status"] = 4
        elif method == "torrent-stop":
            self.current["status"] = 0
        else:
            self.fail("unexpected native method")
        return {"result": "success", "arguments": {}}

    def bound(self, method, arguments, row) -> dict[str, Any]:
        return self.host._media_module._torrent_module.bound_rpc(
            self.native, lambda: self.current["_daemon_epoch"], method, arguments, row
        )

    def refresh(self) -> dict[str, Any]:
        with (
            patch.object(
                self.host.urllib.request,
                "urlopen",
                side_effect=AssertionError("network forbidden"),
            ),
            patch.object(
                self.host.urllib.request,
                "build_opener",
                side_effect=AssertionError("network forbidden"),
            ),
        ):
            return self.controller.refresh(scan=False)

    def add_files(self, count=12) -> None:
        self.current["files"] = [
            {
                "name": f"Show.S01E{index + 1:02d}.mkv",
                "length": 1024,
                "bytesCompleted": 0,
            }
            for index in range(count)
        ]
        self.current["fileStats"] = [
            {"wanted": True, "bytesCompleted": 0} for _index in range(count)
        ]
        self.current["metadataPercentComplete"] = 1

    def initialize_batch(self, *, metainfo=True) -> None:
        self.add_files()
        if not metainfo:
            self.current["torrentFile"] = ""
        self.controller.register_source(self.payload)
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "queued")
        self.assertTrue(self.catalog.state["torrents"][DIGEST]["queue_initialized"])
        self.assertEqual(
            [
                index
                for index, item in enumerate(self.current["fileStats"])
                if item["wanted"]
            ],
            list(range(10)),
        )
        for index in range(10):
            entry = self.current["files"][index]
            (self.download / entry["name"]).write_bytes(b"v" * entry["length"])
            entry["bytesCompleted"] = entry["length"]
            self.current["fileStats"][index]["bytesCompleted"] = entry["length"]
        self.catalog.ingest([copy.deepcopy(self.current)], now=200)
        for index in range(10):
            key = self.catalog.state["torrents"][DIGEST]["file_keys"][str(index)]
            self.catalog.update_progress(
                key, {"playcount": 1, "position": 0, "total": 100, "lastplayed": 200}
            )
        self.actions.clear()

    def restart(self) -> None:
        self.current.update(
            id=3, _daemon_epoch=NEXT_EPOCH, _rpc_session="replacement-session"
        )

    def test_missing_original_evidence_cannot_enable_managed_queue(self) -> None:
        for proof in (
            None,
            {"id": True, "daemon_epoch": EPOCH},
            {"id": 7, "daemon_epoch": ""},
        ):
            payload = {**self.payload}
            if proof is None:
                payload.pop("creation_instance")
            else:
                payload["creation_instance"] = proof
            with self.subTest(proof=proof), self.assertRaises(self.host.MediaError):
                self.controller.register_source(payload)
        self.assertEqual(self.actions, [])
        self.assertEqual(self.catalog.state["sources"], {})

    def test_delayed_creation_replacement_rejected_before_any_emergency_action(
        self,
    ) -> None:
        self.controller.register_source(self.payload)
        self.current.update(id=8, status=4)
        with patch.object(
            self.host._media_module._torrent_module.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=0),
        ):
            result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "creation_instance_changed")
        self.assertTrue(result["queue"][0]["automatic_queue_blocked"])
        self.assertNotIn("paused", result["queue"][0])
        self.assertEqual(self.actions, [])
        self.assertFalse(self.catalog.state["sources"][DIGEST]["managed_queue"])
        self.refresh()
        self.assertEqual(self.actions, [])
        self.assertNotIn(SESSION, self.catalog.path.read_text())

    def test_initial_same_id_different_daemon_cannot_inherit_authority(self) -> None:
        self.controller.register_source(self.payload)
        self.current["_daemon_epoch"] = NEXT_EPOCH
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "creation_instance_changed")
        self.assertEqual(self.actions, [])

    def test_matching_original_intent_can_start_bounded_metadata(self) -> None:
        self.controller.register_source(self.payload)
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "metadata_pending")
        self.assertEqual(
            [action["method"] for action in self.actions],
            ["torrent-set", "torrent-start"],
        )
        self.assertTrue(
            all(action["arguments"]["ids"] == [7] for action in self.actions)
        )
        source = self.catalog.state["sources"][DIGEST]
        self.assertEqual(source["creation_instance"], self.payload["creation_instance"])
        self.assertEqual(source["queue_instance"]["native_id"], 7)
        self.assertNotIn(SESSION, self.catalog.path.read_text())

    def test_replacement_after_initial_verification_never_receives_a_mutation(
        self,
    ) -> None:

        self.controller.register_source(self.payload)
        after_registration = self.reads

        def replace_on_fresh_read(count) -> None:
            if count >= after_registration + 2:
                self.current["id"] = 8

        self.before_snapshot = replace_on_fresh_read
        self.refresh()
        self.assertEqual(self.actions, [])
        self.refresh()
        self.assertEqual(self.actions, [])
        self.assertEqual(
            self.catalog.state["sources"][DIGEST]["queue_authorization_error"],
            "queue_instance_changed",
        )

    def test_initialized_restart_with_unchanged_metainfo_preserves_refill(self) -> None:
        self.initialize_batch()
        original = copy.deepcopy(
            self.catalog.state["sources"][DIGEST]["creation_instance"]
        )
        self.restart()
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "queued")
        self.assertEqual(
            self.actions,
            [
                {
                    "method": "torrent-set",
                    "arguments": {"ids": [3], "files-wanted": [10, 11]},
                }
            ],
        )
        self.assertEqual(
            self.catalog.state["sources"][DIGEST]["creation_instance"], original
        )
        self.assertEqual(
            self.catalog.state["sources"][DIGEST]["queue_instance"]["native_id"], 3
        )
        self.assertEqual(
            self.catalog.state["sources"][DIGEST]["queue_instance"]["daemon_epoch"],
            NEXT_EPOCH,
        )

    def test_initialized_restart_changed_metainfo_cannot_rebind_even_same_added_second(
        self,
    ) -> None:
        self.initialize_batch()
        replacement = self.metainfo.with_suffix(".new")
        replacement.write_bytes(self.metainfo.read_bytes())
        replacement.replace(self.metainfo)
        self.restart()
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "queue_restart_unverified")
        self.assertEqual(self.actions, [])
        self.assertEqual(self.current["status"], 4)

    def test_initialized_restart_without_metainfo_proof_reports_explicit_block(
        self,
    ) -> None:
        self.initialize_batch(metainfo=False)
        self.restart()
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "queue_restart_unverified")
        self.assertEqual(self.actions, [])

    def test_unverified_metadata_receipt_remains_pending_after_restart(self) -> None:
        self.current["torrentFile"] = ""
        self.controller.register_source(self.payload)
        self.refresh()
        record = self.catalog.state["torrents"][DIGEST]
        record["metadata_fetch"]["deadline"] = 1
        original_fetch = copy.deepcopy(record["metadata_fetch"])
        original_source = copy.deepcopy(self.catalog.state["sources"][DIGEST])
        self.restart()
        self.actions.clear()
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "guard_retry_pending")
        self.assertEqual(self.actions, [])
        self.assertEqual(record["metadata_fetch"], original_fetch)
        source = self.catalog.state["sources"][DIGEST]
        for field in ("creation_instance", "queue_instance"):
            self.assertEqual(source[field], original_source[field])
        self.assertEqual(
            source["queue_authorization_error"], "queue_restart_unverified"
        )
        self.assertFalse(source["managed_queue"])
        self.assertFalse(source["start_after_setup"])
        self.assertEqual(self.current["status"], 4)
        self.assertEqual(self.current["downloadLimit"], 1)
        self.assertIs(self.current["downloadLimited"], expr2=True)

    def test_initialized_restart_keeps_an_owner_paused_queue_paused(self) -> None:
        self.initialize_batch()
        self.restart()
        self.current["status"] = 0
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "paused")
        self.assertEqual(self.actions, [])
        self.assertEqual(self.current["status"], 0)

    def test_rotated_csrf_after_preadd_witness_does_not_reject_original(self) -> None:
        self.current["_rpc_session"] = "rotated-before-registration"
        self.controller.register_source(self.payload)
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "metadata_pending")
        self.assertEqual(
            [action["method"] for action in self.actions],
            ["torrent-set", "torrent-start"],
        )
        self.assertEqual(
            self.catalog.state["sources"][DIGEST]["creation_instance"],
            self.payload["creation_instance"],
        )

    def test_initialized_csrf_rotation_preserves_refill_authority(self) -> None:
        self.initialize_batch()
        self.current["_rpc_session"] = "rotated-after-initialization"
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "queued")
        self.assertEqual(
            self.actions,
            [
                {
                    "method": "torrent-set",
                    "arguments": {"ids": [7], "files-wanted": [10, 11]},
                }
            ],
        )

    def test_preadd_epoch_route_requires_existing_bridge_auth(self) -> None:
        auth_value = "fixture-authorization"
        sent = []
        request = SimpleNamespace(
            path="/transmission/instance",
            command="GET",
            headers={},
            token=auth_value,
            send_json=lambda status, body: sent.append((status, body)),
        )
        request.authorized = lambda: self.host.Handler.authorized(request)
        with patch.object(
            self.host, "_transmission_daemon_epoch", return_value=EPOCH
        ) as witness:
            self.host.Handler.handle_route(request)
            witness.assert_not_called()
            self.assertEqual(sent[-1][0], 403)
            request.headers["X-HA-Host-Token"] = auth_value
            self.host.Handler.handle_route(request)
            witness.assert_called_once()
        self.assertEqual(sent[-1], (200, {"ok": True, "daemon_epoch": EPOCH}))
        self.assertIsNone(self.host._MEDIA)
        self.assertEqual(self.actions, [])

    def test_valid_initial_emergency_stop_precedes_catalog_enospc(self) -> None:
        self.add_files()
        self.current["status"] = 4
        self.controller.register_source(self.payload)
        with (
            patch.object(
                self.host._media_module._torrent_module.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=0),
            ),
            patch.object(
                self.catalog, "save", side_effect=OSError(errno.ENOSPC, "fixture full")
            ),
        ):
            result = self.refresh()
        self.assertEqual(result["catalogue"], "unavailable")
        self.assertEqual(
            self.actions, [{"method": "torrent-stop", "arguments": {"ids": [7]}}]
        )

    def _configure_rows(self, rows) -> None:
        self.rows = rows
        self.fail_once = None
        self.crash_once = None
        self.controller.torrents = lambda: copy.deepcopy(self.rows)
        self.controller.torrent_rpc = self._multi_native
        self.controller.torrent_rpc_bound = lambda method, args, row: (
            self.host._media_module._torrent_module.bound_rpc(
                self._multi_native,
                lambda: self.rows[0]["_daemon_epoch"],
                method,
                args,
                row,
            )
        )

    @staticmethod
    def _apply_native_files(row: dict[str, Any], arguments: dict[str, Any]) -> None:
        for index in arguments.get("files-wanted", []):
            row["fileStats"][index]["wanted"] = True
        for index in arguments.get("files-unwanted", []):
            row["fileStats"][index]["wanted"] = False
        row.update(
            {
                key: value
                for key, value in arguments.items()
                if key in {"downloadLimit", "downloadLimited"}
            }
        )

    def _multi_native(self, method, arguments, **options: object) -> dict[str, Any]:
        row = next(row for row in self.rows if row["id"] == arguments["ids"][0])
        self.assertEqual(options.get("expected_session"), row["_rpc_session"])
        self.actions.append({"method": method, "arguments": copy.deepcopy(arguments)})
        if method == "torrent-set":
            self._apply_native_files(row, arguments)
        elif method == "torrent-start":
            row["status"] = 4
        elif method == "torrent-stop":
            row["status"] = 0
        else:
            self.fail("unexpected mutation")
        identity = (method, row["id"])
        if identity == self.fail_once:
            self.fail_once = None
            message = "synthetic response lost after server applied mutation"
            raise OSError(message)
        if identity == self.crash_once:
            self.crash_once = None
            raise SimulatedCrash
        return {"result": "success", "arguments": {}}

    def _row(self, digest, native_id, title, *, count=20, length=10) -> dict[str, Any]:
        row = copy.deepcopy(self.current)
        row.update(
            id=native_id,
            hashString=digest,
            name=title,
            addedDate=100 + native_id,
            torrentFile="",
        )
        row["files"] = [
            {
                "name": f"{title}.S01E{i + 1:02d}.mkv",
                "length": length,
                "bytesCompleted": 0,
            }
            for i in range(count)
        ]
        row["fileStats"] = [{"wanted": True, "bytesCompleted": 0} for _ in range(count)]
        row["metadataPercentComplete"] = 1 if count else 0
        return row

    def _register(self, row, *, start=True) -> dict[str, Any]:
        return self.controller.register_source(
            {
                "hash": row["hashString"],
                "media_type": "series",
                "managed_queue": True,
                "start_after_setup": start,
                "creation_instance": {
                    "id": row["id"],
                    "daemon_epoch": row["_daemon_epoch"],
                },
            }
        )

    def _finish_ten(self, row) -> None:
        for index in range(10):
            entry = row["files"][index]
            (self.download / entry["name"]).write_bytes(b"v" * entry["length"])
            entry["bytesCompleted"] = entry["length"]
            row["fileStats"][index]["bytesCompleted"] = entry["length"]
        self.catalog.ingest(copy.deepcopy(self.rows), now=200)
        for index in range(10):
            key = self.catalog.state["torrents"][row["hashString"]]["file_keys"][
                str(index)
            ]
            self.catalog.update_progress(
                key, {"playcount": 1, "position": 0, "total": 100, "lastplayed": 200}
            )

    def _outstanding_running(self) -> int:
        return sum(
            self.catalog.wanted_remaining(row)
            for row in self.rows
            if row["status"] != 0
        )

    def test_lost_set_response_cannot_overcommit_next_queue(self) -> None:
        first = self._row("a" * 40, 7, "First")
        self._configure_rows([first])
        self._register(first)
        self.refresh()
        self._finish_ten(first)
        second = self._row("b" * 40, 8, "Second")
        self.rows.append(second)
        self._register(second)
        self.catalog.reserve_bytes = 10
        self.fail_once = ("torrent-set", 7)
        self.actions.clear()
        with patch.object(
            self.host._media_module._torrent_module.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=160),
        ):
            self.refresh()
        self.assertLessEqual(self._outstanding_running(), 150, self.actions)
        self.assertEqual(second["status"], 0)

    def test_lost_start_response_cannot_overcommit_next_queue(self) -> None:
        first = self._row("a" * 40, 7, "First")
        second = self._row("b" * 40, 8, "Second")
        self._configure_rows([first, second])
        self._register(first)
        self._register(second)
        self.catalog.reserve_bytes = 10
        self.fail_once = ("torrent-start", 7)
        with patch.object(
            self.host._media_module._torrent_module.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=160),
        ):
            self.refresh()
        self.assertLessEqual(self._outstanding_running(), 150, self.actions)
        self.assertEqual(second["status"], 0)

    def _arming_recovery(self, *, metadata_first) -> None:
        first = self._row("a" * 40, 7, "Running", count=1, length=20 * GIB)
        metadata = self._row("b" * 40, 8, "Metadata", count=0)
        self._configure_rows([first])
        self._register(first)
        with patch.object(
            self.host._media_module._torrent_module.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=100 * GIB),
        ):
            self.refresh()
        self.rows.append(metadata)
        self._register(metadata)
        self.crash_once = ("torrent-start", 8)
        with (
            patch.object(
                self.host._media_module._torrent_module.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=100 * GIB),
            ),
            self.assertRaises(SimulatedCrash),
        ):
            self.refresh()
        self.assertEqual(
            self.catalog.state["torrents"]["b" * 40]["metadata_fetch"]["phase"],
            "arming",
        )
        metadata["files"] = [
            {"name": "Metadata.S01E01.mkv", "length": 200 * GIB, "bytesCompleted": 0}
        ]
        metadata["fileStats"] = [{"wanted": True, "bytesCompleted": 0}]
        self.rows = [metadata, first] if metadata_first else [first, metadata]
        catalog = self.host._media_module.MediaCatalog(
            self.catalog.directory,
            self.catalog.library,
            self.catalog.torrent_directory,
            minimum_size=1,
            reserve_bytes=1024,
        )
        services = self.host._media_module.MediaServices(
            self.forbidden,
            self._multi_native,
            lambda: copy.deepcopy(self.rows),
            lambda: False,
            lambda *_args, **_kwargs: None,
            lambda method, args, row: self.host._media_module._torrent_module.bound_rpc(
                self._multi_native, lambda: EPOCH, method, args, row
            ),
        )
        self.catalog = catalog
        self.controller = self.host._media_module.MediaController(catalog, services)
        self.actions.clear()
        with patch.object(
            self.host._media_module._torrent_module.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=100 * GIB),
        ):
            self.refresh()
        self.assertEqual(first["status"], 4, self.actions)
        self.assertEqual(metadata["status"], 0)
        self.assertFalse(
            any(
                action["method"] == "torrent-stop" and action["arguments"]["ids"] == [7]
                for action in self.actions
            )
        )

    def test_arming_metadata_recovery_precedes_earlier_queue_budget(self) -> None:
        self._arming_recovery(metadata_first=False)

    def test_arming_metadata_recovery_is_independent_of_snapshot_order(self) -> None:
        self._arming_recovery(metadata_first=True)

    def test_terminal_ready_receipt_cannot_block_first_restart_disk_guard(self) -> None:
        self.controller.register_source(self.payload)
        self.refresh()
        self.add_files()
        self.refresh()
        self.assertEqual(
            self.catalog.state["torrents"][DIGEST]["metadata_fetch"]["phase"], "ready"
        )
        self.restart()
        self.actions.clear()
        with patch.object(
            self.host._media_module._torrent_module.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=0),
        ):
            self.refresh()
        self.assertTrue(
            any(
                action["method"] == "torrent-stop" and action["arguments"]["ids"] == [3]
                for action in self.actions
            ),
            self.actions,
        )
        self.assertEqual(self.current["status"], 0)

    def test_owner_pause_before_fresh_selection_check_cancels_start(self) -> None:
        self.add_files(count=24)
        self.current["status"] = 4
        self.controller.register_source(self.payload)

        after_registration = self.reads

        def owner_pause(count) -> None:
            if count >= after_registration + 2:
                self.current["status"] = 0

        self.before_snapshot = owner_pause
        self.refresh()
        self.assertEqual(self.current["status"], 0, self.actions)
        self.assertFalse(
            any(action["method"] == "torrent-start" for action in self.actions)
        )
        self.assertFalse(self.catalog.state["sources"][DIGEST]["start_after_setup"])

    def test_owner_pause_after_selection_cancels_start(self) -> None:
        self.add_files(count=24)
        self.current["status"] = 4
        self.controller.register_source(self.payload)
        native = self.native

        def paused_native(method, arguments, **options: object) -> dict[str, Any]:
            result = native(method, arguments, **options)
            if method == "torrent-set":
                self.current["status"] = 0
            return result

        self.native = paused_native
        self.refresh()
        self.assertEqual(self.current["status"], 0, self.actions)
        self.assertFalse(
            any(action["method"] == "torrent-start" for action in self.actions)
        )
        self.assertFalse(self.catalog.state["sources"][DIGEST]["start_after_setup"])

    def test_failed_selection_retries_exact_bounded_wire_payload_before_start(
        self,
    ) -> None:
        self.add_files(count=24)
        self.controller.register_source(self.payload)
        attempts = []
        fail = [True]

        def selected_bound(method, arguments, current) -> dict[str, Any]:
            if method == "torrent-set":
                attempts.append(copy.deepcopy(arguments))
                if fail[0]:
                    fail[0] = False
                    message = "selection failed before apply"
                    raise OSError(message)
            return self.bound(method, arguments, current)

        self.controller.torrent_rpc_bound = selected_bound
        first = self.refresh()
        self.assertEqual(first["queue"][0]["status"], "error")
        self.assertEqual(self.actions, [])
        self.assertTrue(all(item["wanted"] for item in self.current["fileStats"]))
        second = self.refresh()
        self.assertEqual(second["queue"][0]["status"], "queued")
        self.assertEqual(len(attempts), 2)
        for arguments in attempts:
            self.assertEqual(arguments["ids"], [7])
            self.assertEqual(arguments["files-wanted"], list(range(10)))
            self.assertEqual(arguments["files-unwanted"], list(range(10, 24)))
        self.assertEqual(
            [action["method"] for action in self.actions],
            ["torrent-set", "torrent-start"],
        )
        self.assertEqual(self.current["status"], 4)

    def _movie(self, digest, native_id, title, provider, added) -> dict[str, Any]:
        path = self.download / "Shared.mkv"
        path.write_bytes(title.encode().ljust(16, b"."))
        path.with_suffix(".nfo").write_text(
            f'<movie><title>{title}</title><year>2020</year><uniqueid type="tmdb" default="true">{provider}</uniqueid></movie>'
        )
        self.catalog.register_source({"hash": digest, "media_type": "movies"})
        row = {
            "id": native_id,
            "hashString": digest,
            "name": title,
            "downloadDir": str(self.download),
            "addedDate": added,
            "doneDate": added + 1,
            "status": 6,
            "_daemon_epoch": EPOCH,
            "_rpc_session": SESSION,
            "files": [{"name": path.name, "length": 16, "bytesCompleted": 16}],
            "fileStats": [{"wanted": True, "bytesCompleted": 16}],
        }
        self.catalog.ingest([row], now=added + 1)
        return row

    def _exact(self, selected) -> dict[str, Any]:
        return self.catalog.select_exact(
            selected["content_key"], selected["torrent_hash"], selected["asset_id"]
        )

    def test_verified_readded_a_reclaims_path_without_replaying_b_bytes(self) -> None:
        first = self._movie("a" * 40, 7, "First", 10, 100)
        selected_a = self.catalog.select("movies")
        self.catalog.update_progress(
            selected_a["content_key"],
            {"playcount": 1, "position": 0, "total": 100, "lastplayed": 101},
        )
        self._movie("b" * 40, 8, "Second", 20, 101)
        selected_b = self.catalog.select("movies")
        self._movie("a" * 40, 9, "First", 10, first["addedDate"])
        self.assertEqual(self._exact(selected_a)["resume"]["playcount"], 1)
        with self.assertRaises(self.host.MediaError):
            self._exact(selected_b)
        self.catalog.ingest([first], now=200)
        self.assertEqual(self._exact(selected_a)["resume"]["playcount"], 1)
        with self.assertRaises(self.host.MediaError):
            self._exact(selected_b)
        self._movie("b" * 40, 10, "Second", 20, 101)
        selected_b_now = self.catalog.select("movies")
        self.catalog.ingest([first], now=201)
        self.assertEqual(
            self._exact(selected_b_now)["asset_id"], selected_b_now["asset_id"]
        )
        with self.assertRaises(self.host.MediaError):
            self._exact(selected_a)

    def test_retired_native_library_alias_cannot_reclaim_replacement(self) -> None:
        self._movie("a" * 40, 7, "First", 10, 100)
        selected_a = self.catalog.select("movies")
        second = self._movie("b" * 40, 8, "Second", 20, 101)
        selected_b = self.catalog.select("movies")
        native = {
            "movieid": 1,
            "title": "First",
            "year": 2020,
            "file": selected_a["library_path"],
            "uniqueid": {"tmdb": "10"},
            "playcount": 1,
            "lastplayed": "",
            "resume": {"position": 0, "total": 100},
        }

        def rpc(method, _arguments) -> dict[str, Any]:
            if method == "VideoLibrary.GetMovies":
                return {"movies": [native]}
            if method == "VideoLibrary.GetTVShows":
                return {"tvshows": []}
            if method == "VideoLibrary.GetEpisodes":
                return {"episodes": []}
            raise AssertionError(method)

        self.controller.rpc = rpc
        self.controller.import_library()
        self.assertEqual(self._exact(selected_b)["asset_id"], selected_b["asset_id"])
        self.catalog.ingest([second], now=200)
        self.assertEqual(self._exact(selected_b)["asset_id"], selected_b["asset_id"])
        with self.assertRaises(self.host.MediaError):
            self._exact(selected_a)
        self.assertEqual(
            self.catalog.state["items"][selected_a["content_key"]]["progress"][
                "playcount"
            ],
            1,
        )

    def test_restored_download_schedules_native_reindex_with_retained_history(
        self,
    ) -> None:
        row = self._movie("a" * 40, 7, "First", 10, 100)
        selected = self.catalog.select("movies")
        self.catalog.update_progress(
            selected["content_key"],
            {"playcount": 1, "position": 0, "total": 100, "lastplayed": 101},
        )
        self.catalog.ingest([row], now=102)

        def rpc(method, _arguments) -> dict[str, Any]:
            if method == "XBMC.GetInfoBooleans":
                return {"Library.IsScanningVideo": False}
            if method == "VideoLibrary.GetMovies":
                return {"movies": []}
            if method == "VideoLibrary.GetTVShows":
                return {"tvshows": []}
            if method == "VideoLibrary.GetEpisodes":
                return {"episodes": []}
            if method == "VideoLibrary.Scan":
                return "OK"
            raise AssertionError(method)

        self.controller.rpc = rpc
        self.controller.kodi_running = lambda: True
        with patch.object(self.host.time, "monotonic", return_value=0):
            self.controller.index_pending()
        with patch.object(self.host.time, "monotonic", return_value=2):
            self.controller.index_pending()
        self.assertEqual(self.catalog.state["pending_scan"], [])
        Path(selected["source_path"]).unlink()
        self.catalog.ingest([], now=103)
        self.assertFalse(
            self.catalog.state["items"][selected["content_key"]]["assets"][
                selected["asset_id"]
            ]["available"]
        )
        Path(selected["source_path"]).write_bytes(b"First...........")
        self.catalog.ingest([row], now=104)
        self.assertEqual(self.catalog.state["pending_scan"], ["Movies"])
        self.assertEqual(self._exact(selected)["resume"]["playcount"], 1)

    def test_unverified_restart_metadata_cleanup_cannot_authorize_payload_start(
        self,
    ) -> None:
        self.current["torrentFile"] = ""
        self.controller.register_source(self.payload)
        self.refresh()
        record = self.catalog.state["torrents"][DIGEST]
        original_fetch = copy.deepcopy(record["metadata_fetch"])
        original_source = copy.deepcopy(self.catalog.state["sources"][DIGEST])
        self.restart()
        self.add_files(count=24)
        self.actions.clear()
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "guard_retry_pending")
        self.assertEqual(self.actions, [])
        self.assertEqual(record["metadata_fetch"], original_fetch)
        source = self.catalog.state["sources"][DIGEST]
        for field in ("creation_instance", "queue_instance"):
            self.assertEqual(source[field], original_source[field])
        self.assertEqual(
            source["queue_authorization_error"], "queue_restart_unverified"
        )
        self.assertFalse(source["managed_queue"])
        self.assertFalse(source["start_after_setup"])
        self.assertEqual(self.current["status"], 4)
        self.assertEqual(self.current["downloadLimit"], 1)
        self.assertIs(self.current["downloadLimited"], expr2=True)
        result = self.refresh()
        self.assertEqual(result["queue"][0]["status"], "guard_retry_pending")
        self.assertEqual(self.actions, [])
        self.assertEqual(record["metadata_fetch"], original_fetch)


if __name__ == "__main__":
    unittest.main()
