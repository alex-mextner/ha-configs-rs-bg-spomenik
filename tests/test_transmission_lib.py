"""Regression tests for the shared Transmission library."""

from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from transmission_lib import (
    TransmissionClient,
    TransmissionError,
    error_report,
    normalize_torrent,
)


class RPCResponse(io.BytesIO):
    """Provide a byte stream for a simulated Transmission RPC response."""


class TransmissionTests(unittest.TestCase):
    """Verify transmission behavior."""

    def test_negotiates_and_reuses_session(self) -> None:
        client = TransmissionClient()

        def response() -> RPCResponse:
            return RPCResponse(b'{"result":"success","arguments":{"torrents":[]}}')

        conflict = HTTPError(
            client.url,
            409,
            "Conflict",
            {"X-Transmission-Session-Id": "test-session"},
            None,
        )
        with patch(
            "urllib.request.urlopen", side_effect=[conflict, response(), response()]
        ) as request:
            self.assertEqual(client.torrents(), [])
            self.assertEqual(client.torrents(), [])
            self.assertEqual(request.call_count, 3)
            self.assertEqual(
                request.call_args.args[0].get_header("X-transmission-session-id"),
                "test-session",
            )

    def test_rpc_result_failure(self) -> None:
        client = TransmissionClient()
        with (
            patch(
                "urllib.request.urlopen",
                return_value=RPCResponse(b'{"result":"permission denied"}'),
            ),
            self.assertRaises(TransmissionError),
        ):
            client.torrents()

    def test_fractional_percentage(self) -> None:
        self.assertEqual(normalize_torrent({"percentDone": 0.005})["percent_done"], 0.5)

    def test_reports_probe_failure(self) -> None:
        client = TransmissionClient()
        with patch.object(client, "torrents", side_effect=TransmissionError("offline")):
            report = error_report(client)
        self.assertFalse(report["ok"])
        self.assertEqual(report["probe_error"], "offline")

    def test_error_report(self) -> None:
        client = TransmissionClient()
        with patch.object(
            client,
            "torrents",
            return_value=[
                normalize_torrent({"id": 2, "error": 1, "errorString": "problem"})
            ],
        ):
            report = error_report(client)
        self.assertTrue(report["ok"])
        self.assertEqual(report["count"], 1)

    def test_remove_preserves_files(self) -> None:
        client = TransmissionClient()
        with (
            patch.object(client, "torrents", return_value=[{"id": 3}]),
            patch.object(client, "rpc") as rpc,
        ):
            client.control("remove", 3)
            rpc.assert_called_once_with(
                "torrent-remove", {"ids": [3], "delete-local-data": False}
            )

    def test_unknown_id_does_not_mutate(self) -> None:
        client = TransmissionClient()
        with (
            patch.object(client, "torrents", return_value=[]),
            patch.object(client, "rpc") as rpc,
        ):
            with self.assertRaises(TransmissionError):
                client.control("start", 3)
            rpc.assert_not_called()


class DirectSelectionTests(unittest.TestCase):
    """Direct RPC clients cannot bypass Home Assistant's selection coordinator."""

    def test_direct_selection_refuses_before_any_rpc(self) -> None:
        client = TransmissionClient("http://rpc.invalid/transmission/rpc")
        for start in (False, True):
            with self.subTest(start=start):
                with (
                    patch.object(
                        client, "files", return_value=[{"index": 0, "wanted": True}]
                    ) as files,
                    patch.object(client, "rpc", return_value={}) as rpc,
                    patch("urllib.request.urlopen") as request,
                    self.assertRaisesRegex(
                        TransmissionError, "HomeAssistantTransmissionClient"
                    ),
                ):
                    client.select_files(1, [0], start=start)
                files.assert_not_called()
                rpc.assert_not_called()
                request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
