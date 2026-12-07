"""Regression tests for the shared Transmission library."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from transmission_lib import TransmissionClient, TransmissionError, error_report, normalize_torrent

class RPCResponse(io.BytesIO):
    pass

class TransmissionTests(unittest.TestCase):
    def test_negotiates_and_reuses_session(self):
        client = TransmissionClient()
        response = lambda: RPCResponse(b'{"result":"success","arguments":{"torrents":[]}}')
        conflict = HTTPError(client.url, 409, "Conflict", {"X-Transmission-Session-Id": "test-session"}, None)
        with patch("urllib.request.urlopen", side_effect=[conflict, response(), response()]) as request:
            self.assertEqual(client.torrents(), [])
            self.assertEqual(client.torrents(), [])
            self.assertEqual(request.call_count, 3)
            self.assertEqual(request.call_args.args[0].get_header("X-transmission-session-id"), "test-session")

    def test_rpc_result_failure(self):
        client = TransmissionClient()
        with patch("urllib.request.urlopen", return_value=RPCResponse(b'{"result":"permission denied"}')):
            with self.assertRaises(TransmissionError):
                client.torrents()

    def test_fractional_percentage(self):
        self.assertEqual(normalize_torrent({"percentDone": 0.005})["percent_done"], 0.5)

    def test_reports_probe_failure(self):
        client = TransmissionClient()
        with patch.object(client, "torrents", side_effect=TransmissionError("offline")):
            report = error_report(client)
        self.assertFalse(report["ok"])
        self.assertEqual(report["probe_error"], "offline")

    def test_error_report(self):
        client = TransmissionClient()
        with patch.object(client, "torrents", return_value=[normalize_torrent({"id": 2, "error": 1, "errorString": "problem"})]):
            report = error_report(client)
        self.assertTrue(report["ok"])
        self.assertEqual(report["count"], 1)

    def test_remove_preserves_files(self):
        client = TransmissionClient()
        with patch.object(client, "torrents", return_value=[{"id": 3}]), patch.object(client, "rpc") as rpc:
            client.control("remove", 3)
            rpc.assert_called_once_with("torrent-remove", {"ids": [3], "delete-local-data": False})

    def test_unknown_id_does_not_mutate(self):
        client = TransmissionClient()
        with patch.object(client, "torrents", return_value=[]), patch.object(client, "rpc") as rpc:
            with self.assertRaises(TransmissionError):
                client.control("start", 3)
            rpc.assert_not_called()

if __name__ == "__main__":
    unittest.main()
