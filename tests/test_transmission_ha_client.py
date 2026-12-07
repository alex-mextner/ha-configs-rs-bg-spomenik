"""The portable client uses the dashboard's actual service contracts."""

from __future__ import annotations

import io
import json
import sys
import unittest
import urllib.request
from email.message import Message
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.response import addinfourl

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
        with patch("urllib.request.OpenerDirector.open", boundary):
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
        with patch("urllib.request.OpenerDirector.open", boundary):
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
        with patch("urllib.request.OpenerDirector.open", boundary):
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
            patch("urllib.request.OpenerDirector.open", HTTPBoundary([[]])),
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


class RedirectBoundary(urllib.request.BaseHandler):
    """Return synthetic redirects without opening a socket."""

    handler_order = 100

    def __init__(self, redirects: dict[str, str]) -> None:
        self.redirects = redirects
        self.requests: list[tuple[str, str | None]] = []

    def http_open(self, request: urllib.request.Request) -> Any:
        self.requests.append((request.full_url, request.get_header("Authorization")))
        headers = Message()
        target = self.redirects.get(request.full_url)
        if target is not None:
            headers["Location"] = target
        response = addinfourl(
            io.BytesIO(b'{"ok":true}'),
            headers,
            request.full_url,
            302 if target is not None else 200,
        )
        response.msg = "Found" if target is not None else "OK"
        return response

    https_open = http_open


class HARedirectTests(unittest.TestCase):
    """Keep the synthetic HA bearer token on its configured origin."""

    def request(self, redirects: dict[str, str]) -> tuple[bytes, RedirectBoundary]:
        boundary = RedirectBoundary(redirects)
        build_opener = urllib.request.build_opener

        build = partial(build_opener, boundary)

        with (
            patch.object(urllib.request, "_opener", build_opener(boundary)),
            patch.object(urllib.request, "build_opener", side_effect=build),
            patch("socket.create_connection", side_effect=AssertionError("No network")),
        ):
            client = HomeAssistantTransmissionClient(
                "synthetic-bearer-for-unit-tests", "https://ha.invalid"
            )
            return client._request("/api/status"), boundary

    def test_redirect_rejects_other_origin_before_transmitting_token(self) -> None:
        for target in (
            "https://other.invalid/collect",
            "https://ha.invalid:8443/collect",
            "http://ha.invalid/collect",
            "ftp://ha.invalid/collect",
        ):
            with self.subTest(target=target):
                boundary = RedirectBoundary({"https://ha.invalid/api/status": target})
                build_opener = urllib.request.build_opener

                build = partial(build_opener, boundary)

                with (
                    patch.object(urllib.request, "_opener", build_opener(boundary)),
                    patch.object(urllib.request, "build_opener", side_effect=build),
                    patch(
                        "socket.create_connection",
                        side_effect=AssertionError("No network"),
                    ),
                ):
                    client = HomeAssistantTransmissionClient(
                        "synthetic-bearer-for-unit-tests", "https://ha.invalid"
                    )
                    with self.assertRaises(TransmissionError):
                        client._request("/api/status")
                self.assertEqual(
                    boundary.requests,
                    [
                        (
                            "https://ha.invalid/api/status",
                            "Bearer synthetic-bearer-for-unit-tests",
                        )
                    ],
                )

    def test_redirect_allows_same_origin_with_normalized_default_port(self) -> None:
        data, boundary = self.request(
            {"https://ha.invalid/api/status": "https://HA.INVALID:443/api/ready"}
        )
        self.assertEqual(data, b'{"ok":true}')
        self.assertEqual(len(boundary.requests), 2)
        self.assertEqual(
            {header for _, header in boundary.requests},
            {"Bearer synthetic-bearer-for-unit-tests"},
        )

    def test_redirect_checks_every_hop_before_a_different_origin(self) -> None:
        boundary = RedirectBoundary(
            {
                "https://ha.invalid/api/status": "/api/next",
                "https://ha.invalid/api/next": "https://other.invalid/collect",
            }
        )
        build_opener = urllib.request.build_opener

        build = partial(build_opener, boundary)

        with (
            patch.object(urllib.request, "_opener", build_opener(boundary)),
            patch.object(urllib.request, "build_opener", side_effect=build),
            patch("socket.create_connection", side_effect=AssertionError("No network")),
        ):
            client = HomeAssistantTransmissionClient(
                "synthetic-bearer-for-unit-tests", "https://ha.invalid"
            )
            with self.assertRaises(TransmissionError):
                client._request("/api/status")
        self.assertEqual(
            [url for url, _ in boundary.requests],
            ["https://ha.invalid/api/status", "https://ha.invalid/api/next"],
        )


if __name__ == "__main__":
    unittest.main()
