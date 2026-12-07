"""Keep the shared command-line sensor contract without real RPC calls."""

from __future__ import annotations

import io
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import transmission_errors as sensor
from transmission_lib import TransmissionError


class TransmissionSensorTests(TestCase):
    """Verify transmission sensor behavior."""

    def test_invalid_authority_is_rejected_before_client_creation(self) -> None:
        urls = (
            "file:///etc/hosts",
            "ftp://host/rpc",
            "http:///rpc",
            "https://host:bad/rpc",
            "http://bad host/rpc",
            "https://host:65536/rpc",
        )
        for url in urls:
            with (
                self.subTest(url=url),
                patch.dict(os.environ, {"TRANSMISSION_RPC_URL": url}),
                patch.object(sensor, "TransmissionClient") as client,
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(sensor.main(), 0)
                client.assert_not_called()
                record = json.loads(output.getvalue())
                self.assertFalse(record["ok"])
                self.assertEqual(record["errors"], [])
                self.assertEqual(record["torrents"], [])
                self.assertTrue(record["probe_error"])

    def test_http_authority_keeps_the_configured_endpoint(self) -> None:
        url = "https://127.0.0.1:9091/transmission/rpc"
        with (
            patch.dict(os.environ, {"TRANSMISSION_RPC_URL": url}),
            patch.object(sensor, "TransmissionClient") as client,
            redirect_stdout(io.StringIO()) as output,
        ):
            client.return_value.torrents.return_value = []
            self.assertEqual(sensor.main(), 0)
            client.assert_called_once_with(url)
        self.assertEqual(
            json.loads(output.getvalue()),
            {"ok": True, "count": 0, "errors": [], "torrents": [], "probe_error": None},
        )

    def test_probe_error_is_json_with_a_zero_exit_status(self) -> None:
        with (
            patch.dict(os.environ, {"TRANSMISSION_RPC_URL": "http://127.0.0.1/rpc"}),
            patch.object(sensor, "TransmissionClient") as client,
            redirect_stdout(io.StringIO()) as output,
        ):
            client.return_value.torrents.side_effect = TransmissionError(
                "fixture failure"
            )
            self.assertEqual(sensor.main(), 0)
        self.assertEqual(
            json.loads(output.getvalue()),
            {
                "ok": False,
                "count": 0,
                "errors": [],
                "torrents": [],
                "probe_error": "fixture failure",
            },
        )

    def test_torrent_errors_use_the_shared_normalized_fields(self) -> None:
        torrent = {
            "id": 4,
            "error": 2,
            "error_string": "fixture error",
            "percent_done": 12.5,
        }
        with (
            patch.dict(os.environ, {"TRANSMISSION_RPC_URL": "http://127.0.0.1/rpc"}),
            patch.object(sensor, "TransmissionClient") as client,
            redirect_stdout(io.StringIO()) as output,
        ):
            client.return_value.torrents.return_value = [torrent]
            self.assertEqual(sensor.main(), 0)
        self.assertEqual(
            json.loads(output.getvalue()),
            {
                "ok": True,
                "count": 1,
                "errors": [torrent],
                "torrents": [torrent],
                "probe_error": None,
            },
        )
