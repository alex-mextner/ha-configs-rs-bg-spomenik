"""The portable client uses the dashboard's actual service contracts."""

from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from transmission_lib import (
    HomeAssistantTransmissionClient,
    TransmissionClient,
    TransmissionError,
)


class HTTPBoundary:
    """Provide the h t t p boundary test fixture."""

    def __init__(self, responses) -> None:
        self.responses = iter(responses)
        self.requests = []

    def __call__(self, request, **kwargs: Any) -> Any:
        self.requests.append(
            (
                request.method,
                request.full_url,
                json.loads(request.data) if request.data else None,
            )
        )
        return io.BytesIO(json.dumps(next(self.responses)).encode())


class HAClientTests(unittest.TestCase):
    """Verify h a client behavior."""

    def test_save_login_and_local_status_share_native_services(self) -> None:
        client = HomeAssistantTransmissionClient("fixture-token", "http://ha.invalid")
        boundary = HTTPBoundary(
            [
                {
                    "service_response": {
                        "ok": True,
                        "password_saved": True,
                        "password_save_ok": True,
                    }
                },
                {
                    "service_response": {
                        "ok": False,
                        "status": "requires_user_verification",
                        "password_saved": True,
                    }
                },
                {
                    "service_response": {
                        "ok": False,
                        "status": "unverified",
                        "password_saved": True,
                    }
                },
            ]
        )
        with patch("urllib.request.urlopen", boundary):
            self.assertTrue(
                client.save_credentials("ultra", "fixture-password")["password_saved"]
            )
            self.assertEqual(client.login()["status"], "requires_user_verification")
            self.assertTrue(client.auth_status(local_only=True)["password_saved"])
        self.assertEqual(
            [request[1].split("/api/services/")[1] for request in boundary.requests],
            [
                "rutracker_transmission/save_credentials?return_response",
                "rutracker_transmission/login?return_response",
                "rutracker_transmission/status?return_response",
            ],
        )
        self.assertEqual(boundary.requests[-1][2], {"local_only": True})
        self.assertEqual(
            boundary.requests[1][2], {"username": "", "password": "", "method": "http"}
        )

    def test_search_selection_and_add_use_shared_results(self) -> None:
        client = HomeAssistantTransmissionClient("fixture-token", "http://ha.invalid")
        rows = {
            "query": "Example Series",
            "status": "done",
            "results": [{"id": "rt-123", "downloadable": True}],
        }
        boundary = HTTPBoundary(
            [
                {"service_response": rows},
                {"service_response": rows},
                {"service_response": {"ok": True, "selected_result_id": "rt-123"}},
                {
                    "service_response": {
                        "ok": True,
                        "topic_id": "123",
                        "transmission": {"torrent_added": {"id": 4}},
                    }
                },
            ]
        )
        with patch("urllib.request.urlopen", boundary):
            self.assertEqual(
                client.search("Example Series")["results"][0]["id"], "rt-123"
            )
            self.assertEqual(client.results()["query"], "Example Series")
            self.assertEqual(
                client.select_result("rt-123")["selected_result_id"], "rt-123"
            )
            self.assertTrue(client.add(paused=True)["ok"])
        self.assertEqual(boundary.requests[0][2]["verify_mode"], "none")
        self.assertEqual(
            boundary.requests[2][1],
            "http://ha.invalid/api/services/rutracker_transmission/select_result?return_response",
        )
        self.assertEqual(boundary.requests[2][2], {"result_id": "rt-123"})
        self.assertEqual(boundary.requests[-1][2], {"paused": True})

    def test_files_selection_and_verify_use_registered_custom_actions(self) -> None:
        client = HomeAssistantTransmissionClient("fixture-token", "http://ha.invalid")
        boundary = HTTPBoundary(
            [
                {
                    "service_response": {
                        "ok": True,
                        "torrent_id": 4,
                        "files": [{"index": 0, "name": "episode.mkv"}],
                    }
                },
                {
                    "service_response": {
                        "ok": True,
                        "torrent_id": 4,
                        "wanted": [0],
                        "started": False,
                    }
                },
                {"service_response": {"ok": True, "torrent_id": 4}},
            ]
        )
        with patch("urllib.request.urlopen", boundary):
            self.assertEqual(client.files(4)[0]["index"], 0)
            self.assertTrue(client.select_files(4, [0])["ok"])
            client.control("verify", 4)
        self.assertEqual(
            boundary.requests[1][2], {"torrent_id": 4, "wanted": [0], "start": False}
        )
        self.assertTrue(boundary.requests[2][1].endswith("/verify?return_response"))

    def test_invalid_service_response_is_not_reported_as_success(self) -> None:
        client = HomeAssistantTransmissionClient("fixture-token")
        with (
            patch("urllib.request.urlopen", HTTPBoundary([[]])),
            self.assertRaises(TransmissionError),
        ):
            client.search("Example")


class DirectSelectionTests(unittest.TestCase):
    """Verify direct selection behavior."""

    def test_selection_pauses_sets_exact_indices_checks_them_and_only_then_starts(
        self,
    ) -> None:
        client = TransmissionClient()
        before = [
            {"index": 0, "wanted": True},
            {"index": 1, "wanted": True},
            {"index": 2, "wanted": True},
        ]
        after = [
            {"index": 0, "wanted": True},
            {"index": 1, "wanted": False},
            {"index": 2, "wanted": True},
        ]
        with (
            patch.object(client, "files", side_effect=[before, after]),
            patch.object(client, "rpc", return_value={}) as rpc,
        ):
            result = client.select_files(5, [2, 0], start=True)
        self.assertEqual(result["wanted"], [0, 2])
        self.assertEqual(
            [call.args for call in rpc.call_args_list],
            [
                ("torrent-stop", {"ids": [5]}),
                (
                    "torrent-set",
                    {"ids": [5], "files-wanted": [0, 2], "files-unwanted": [1]},
                ),
                ("torrent-start", {"ids": [5]}),
            ],
        )

    def test_unknown_file_is_rejected_before_any_mutation(self) -> None:
        client = TransmissionClient()
        with (
            patch.object(client, "files", return_value=[{"index": 0, "wanted": True}]),
            patch.object(client, "rpc") as rpc,
            self.assertRaises(ValueError),
        ):
            client.select_files(5, [4])
        rpc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
