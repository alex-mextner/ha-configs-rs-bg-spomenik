# Copyright (C) 2026 alex-mextner
"""Verify the receiver uses only the existing authenticated local bridge."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_youtube_cast_backend as backend  # noqa: E402 - standalone discovery
from ha_youtube_cast import CastRejected  # noqa: E402


class PhoneBridgeClientTests(unittest.TestCase):
    """Keep expected guard refusal distinct from transport or protocol failure."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="phone-client-")
        self.addCleanup(self.temp.cleanup)
        home = Path(self.temp.name)
        directory = home / ".config/ha-host-actions"
        directory.mkdir(parents=True)
        path = directory / "token"
        path.write_text("synthetic-host-token", encoding="utf-8")
        path.chmod(0o600)
        self.home = patch.object(backend.Path, "home", return_value=home)
        self.home.start()
        self.addCleanup(self.home.stop)
        self.client = backend.BridgeBackend({})
        self.client.opener = Mock()

    def test_fixed_origin_matches_existing_host_listener(self) -> None:
        self.client.opener.open.return_value = io.BytesIO(
            json.dumps({"ok": True, "protocol": 1, "ready": True}).encode()
        )
        self.assertTrue(self.client.ready())
        request = self.client.opener.open.call_args.args[0]
        self.assertEqual(
            request.full_url, "http://172.20.0.1:8787/kodi/cast/capabilities"
        )
        self.assertEqual(request.get_header("X-ha-host-token"), "synthetic-host-token")

    def test_other_origins_are_not_accepted(self) -> None:
        with self.assertRaises(CastRejected):
            backend.BridgeBackend({"bridge_url": "http://unrelated.invalid:8787"})

    def test_expected_http_guard_rejection_is_a_typed_rejection(self) -> None:
        response = io.BytesIO(
            json.dumps(
                {"ok": False, "protocol": 1, "error": "queue_parent_superseded"}
            ).encode()
        )
        self.client.opener.open.side_effect = HTTPError(
            backend.BRIDGE_ORIGIN, 409, "Conflict", {}, response
        )
        with self.assertRaisesRegex(CastRejected, "cast_command_rejected"):
            self.client._call("/kodi/cast", {})

    def test_nonprotocol_conflict_remains_an_unknown_http_failure(self) -> None:
        self.client.opener.open.side_effect = HTTPError(
            backend.BRIDGE_ORIGIN, 409, "Conflict", {}, io.BytesIO(b"unrelated")
        )
        with self.assertRaises(HTTPError):
            self.client._call("/kodi/cast", {})

    def test_transient_server_failure_is_not_an_admission_rejection(self) -> None:
        self.client.opener.open.side_effect = HTTPError(
            backend.BRIDGE_ORIGIN, 503, "Unavailable", {}, io.BytesIO(b"{}")
        )
        with self.assertRaises(HTTPError):
            self.client._call("/kodi/cast", {})
