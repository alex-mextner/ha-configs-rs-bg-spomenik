"""Transmission mutation boundaries use isolated HTTP and daemon witnesses."""

# Preserve nonpackage pytest/unittest discovery and real unittest assertions.
# ruff: noqa: PT009, PT027, INP001
import importlib.util
import io
import json
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


class TorrentInstanceTests(unittest.TestCase):
    """Reject stale mutation targets without contacting any native service."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "host_media_instance_tests", ROOT / "scripts/host/ha-host-actions.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture_module_unavailable"
            raise ImportError(message)
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    @staticmethod
    def conflict() -> urllib.error.HTTPError:
        """Return a synthetic refreshed-session challenge."""
        headers = Message()
        headers["X-Transmission-Session-Id"] = "replacement-session"
        return urllib.error.HTTPError(
            "http://127.0.0.1:9091/transmission/rpc", 409, "fixture", headers, None
        )

    def test_bound_conflict_never_replays_a_mutation(self) -> None:
        current = {
            "id": 7,
            "_daemon_epoch": "same-daemon",
            "_rpc_session": "old-session",
        }
        with (
            patch.object(
                self.host, "_transmission_daemon_epoch", return_value="same-daemon"
            ),
            patch.object(self.host.urllib.request, "build_opener") as build,
            self.assertRaisesRegex(
                self.host.MediaError, "^transmission_session_changed$"
            ),
        ):
            build.return_value.open.side_effect = self.conflict()
            self.host.transmission_bound_rpc(
                "torrent-set", {"ids": [7], "downloadLimit": 25}, current
            )
        opened = build.return_value.open
        opened.assert_called_once()
        request = opened.call_args.args[0]
        self.assertEqual(json.loads(request.data)["arguments"]["ids"], [7])
        self.assertEqual(request.get_header("X-transmission-session-id"), "old-session")

    def test_legacy_rpc_still_negotiates_a_session(self) -> None:
        response = io.BytesIO(
            json.dumps({"result": "success", "arguments": {}}).encode()
        )
        with patch.object(self.host.urllib.request, "build_opener") as build:
            opened = build.return_value.open
            opened.side_effect = [self.conflict(), response]
            result = self.host.transmission_rpc("torrent-start", {"ids": ["a" * 40]})
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(
            opened.call_args.args[0].get_header("X-transmission-session-id"),
            "replacement-session",
        )
        self.assertNotIn("_rpc_session", result)
        self.assertEqual(
            json.loads(opened.call_args.args[0].data)["arguments"]["ids"], ["a" * 40]
        )

    def test_changed_daemon_or_hash_target_never_reaches_rpc(self) -> None:
        current = {
            "id": 7,
            "_daemon_epoch": "old-daemon",
            "_rpc_session": "old-session",
        }
        for ids, error in (
            ([7], "transmission_daemon_changed"),
            (["a" * 40], "transmission_instance_required"),
        ):
            with (
                self.subTest(ids=ids),
                patch.object(
                    self.host, "_transmission_daemon_epoch", return_value="new-daemon"
                ),
                patch.object(self.host, "transmission_rpc") as rpc,
                self.assertRaisesRegex(self.host.MediaError, "^" + error + "$"),
            ):
                try:
                    self.host.transmission_bound_rpc(
                        "torrent-stop", {"ids": ids}, current
                    )
                finally:
                    rpc.assert_not_called()

    def test_remote_endpoint_cannot_borrow_the_local_daemon_witness(self) -> None:
        with (
            patch.object(
                self.host,
                "TRANSMISSION_RPC_URL",
                new="http://example.invalid:9091/transmission/rpc",
            ),
            patch.object(self.host.subprocess, "run") as command,
            self.assertRaisesRegex(
                self.host.MediaError, "^transmission_local_instance_required$"
            ),
        ):
            try:
                self.host._transmission_daemon_epoch()
            finally:
                command.assert_not_called()

    def test_snapshot_rejects_a_daemon_change_during_read(self) -> None:
        with (
            patch.object(
                self.host, "_transmission_daemon_epoch", side_effect=["old", "new"]
            ),
            patch.object(
                self.host, "transmission_torrents", return_value=[{"id": 7}]
            ) as snapshot,
            self.assertRaisesRegex(
                self.host.MediaError, "^transmission_daemon_changed$"
            ),
        ):
            self.host.transmission_media_torrents()
        snapshot.assert_called_once_with(timeout=None, with_session=True)

    def test_successful_snapshot_carries_only_private_ephemeral_witness_fields(
        self,
    ) -> None:
        row: dict[str, Any] = {"id": 7, "hashString": "a" * 40}
        with (
            patch.object(
                self.host, "_transmission_daemon_epoch", return_value="daemon"
            ),
            patch.object(
                self.host,
                "transmission_rpc",
                return_value={
                    "arguments": {"torrents": [row]},
                    "_rpc_session": "session",
                },
            ),
        ):
            result = self.host.transmission_media_torrents()
        self.assertEqual(result[0]["_rpc_session"], "session")
        self.assertEqual(result[0]["_daemon_epoch"], "daemon")
        self.assertNotIn("_rpc_session", row)
