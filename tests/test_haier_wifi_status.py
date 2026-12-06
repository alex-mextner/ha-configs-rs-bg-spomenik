# Copyright (c) 2026 The ha-configs-rs-bg-spomenik contributors
"""Bounded offline checks for the status-only Haier preflight."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "haier_wifi_status", ROOT / "scripts/haier_wifi_status.py"
)
if SPEC is None or SPEC.loader is None:
    message = "Cannot load the local preflight test target"
    raise RuntimeError(message)
PREFLIGHT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PREFLIGHT)
SYNTHETIC_MAC = "020000000001"
SYNTHETIC_HOST = "10.23.45.67"


class Writer:
    """Record the pinned client frame without a socket."""

    def __init__(self) -> None:
        self.frames = []
        self.closed = False

    def write(self, frame: bytes) -> None:
        self.frames.append(frame)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class OfflinePreparationTests(unittest.TestCase):
    """Exercise safe defaults and private target handling without hardware."""

    def test_default_and_help_never_open_connection_and_log_privately(self) -> None:
        for args in ([], ["--help"]):
            with self.subTest(args=args):
                output, errors = io.StringIO(), io.StringIO()
                with (
                    patch.object(
                        asyncio,
                        "open_connection",
                        side_effect=AssertionError("network"),
                    ),
                    contextlib.redirect_stdout(output),
                    contextlib.redirect_stderr(errors),
                ):
                    self.assertEqual(PREFLIGHT.main(args), 0)
                paths = set(re.findall(r"log=(/\S+)", errors.getvalue()))
                self.assertEqual(len(paths), 1)
                for name in paths:
                    path = Path(name)
                    self.addCleanup(path.unlink)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    self.assertIn("complete exit_code=0", path.read_text())
                if not args:
                    self.assertFalse(json.loads(output.getvalue())["network_access"])

    def test_target_must_be_private_explicit_and_outside_repo(self) -> None:
        with self.assertRaisesRegex(PREFLIGHT.PreflightError, "outside_repository"):
            PREFLIGHT.load_target(ROOT / "target.json")
        with tempfile.TemporaryDirectory(prefix="haier-preflight-test-") as folder:
            path = Path(folder) / "target.json"
            path.write_text(json.dumps({"host": SYNTHETIC_HOST, "mac": SYNTHETIC_MAC}))
            path.chmod(0o644)
            with self.assertRaisesRegex(PREFLIGHT.PreflightError, "owner_only"):
                PREFLIGHT.load_target(path)
            path.chmod(0o600)
            self.assertEqual(PREFLIGHT.load_target(path)["mac"], SYNTHETIC_MAC)
            for host in (None, "haier.local", "203.0.113.8"):
                path.write_text(json.dumps({"host": host, "mac": SYNTHETIC_MAC}))
                with self.assertRaises(PREFLIGHT.PreflightError):
                    PREFLIGHT.load_target(path)

    def test_source_change_fails_before_import(self) -> None:
        with (
            patch.object(PREFLIGHT, "PROTOCOL_SHA256", "0" * 64),
            self.assertRaisesRegex(PREFLIGHT.PreflightError, "digest_mismatch"),
        ):
            PREFLIGHT.load_protocol()


class StatusOnlyTests(unittest.IsolatedAsyncioTestCase):
    """Bound the real upstream read path to one in-memory query."""

    async def test_pinned_client_sends_only_one_status_query(self) -> None:
        protocol = PREFLIGHT.load_protocol()
        words = [22, 0, 0, 0, 0, 2, 3, 0, 0, 0, 0, 8]
        data = b"".join(word.to_bytes(2, "big") for word in words)
        reply = protocol.build_frame(0x02, b"\x6d\x01", data)
        header = bytearray(80)
        header[2:4] = protocol.MARKER_RX.to_bytes(2, "big")
        header[79] = len(reply)
        reader = asyncio.StreamReader()
        reader.feed_data(bytes(header) + reply)
        reader.feed_eof()
        writer = Writer()
        connection = AsyncMock(return_value=(reader, writer))
        with patch.object(protocol.asyncio, "open_connection", connection):
            status = await PREFLIGHT.read_status(
                protocol, {"host": SYNTHETIC_HOST, "mac": SYNTHETIC_MAC}
            )
        connection.assert_awaited_once_with(SYNTHETIC_HOST, 56800)
        self.assertEqual(len(writer.frames), 1)
        self.assertEqual(writer.frames[0][80:], protocol.build_frame(0x01, b"\x4d\x01"))
        self.assertTrue(writer.closed)
        self.assertTrue(status["diagnostic_only"])
        self.assertFalse(status["verified"])
        self.assertFalse(status["power"])
        self.assertEqual(status["mode"], "heat")
        self.assertEqual(status["target_temperature"], 24)
        self.assertNotIn(SYNTHETIC_HOST, json.dumps(status))
        self.assertNotIn(SYNTHETIC_MAC, json.dumps(status))

    async def test_control_payload_is_rejected_before_serialization(self) -> None:
        protocol = PREFLIGHT.load_protocol()
        with self.assertRaisesRegex(PREFLIGHT.PreflightError, "non_status"):
            protocol._envelope(
                protocol.build_frame(0x01, b"\x4d\x02"), SYNTHETIC_MAC, 1
            )


if __name__ == "__main__":
    unittest.main()
