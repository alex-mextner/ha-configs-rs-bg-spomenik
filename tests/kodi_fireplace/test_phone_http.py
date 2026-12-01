# Copyright (C) 2026 alex-mextner
"""Exercise real authenticated HTTP dispatch with bounded phone-only schemas."""

from __future__ import annotations

import http.client
import json
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_host_http as host_http  # noqa: E402 - standalone discovery
from ha_youtube_cast import CastRejected  # noqa: E402


class ManifestError(Exception):
    """Retain the existing manifest error class."""


class FireplaceError(Exception):
    """Retain the existing controller error class."""


class KeyboardError(Exception):
    """Retain the existing keyboard error class."""


class InputError(Exception):
    """Retain the existing input error class."""


class PhoneHttpTests(unittest.TestCase):
    """Run loopback transport only inside the remote automated test runner."""

    def setUp(self) -> None:
        self.action = Mock(return_value={"protocol": 1, "phase": "pending"})
        self.audited = threading.Event()
        self.audit = Mock(side_effect=lambda *_args, **_kwargs: self.audited.set())
        self.host = {
            "read_secret": lambda _path: "contract-host-token",
            "TOKEN_FILE": Path("unused"),
            "ROUTES": {
                ("GET", "/kodi/cast/capabilities"): lambda: {
                    "protocol": 1,
                    "ready": False,
                },
                ("POST", "/kodi/cast"): self.action,
                ("POST", "/kodi/airplay"): self.action,
                ("POST", "/kodi/cast/event"): self.action,
                ("GET", "/kodi/cast/manifest"): lambda _query: b"<MPD/>",
                ("POST", "/legacy"): self.action,
            },
            "BODY_ROUTES": {
                ("POST", "/kodi/airplay"),
                ("POST", "/kodi/cast"),
                ("POST", "/kodi/cast/event"),
                ("POST", "/legacy"),
            },
            "QUERY_ROUTES": {("GET", "/kodi/cast/manifest")},
            "ManifestError": ManifestError,
            "FireplaceError": FireplaceError,
            "KeyboardFailure": KeyboardError,
            "InvalidInput": InputError,
            "CastRejected": CastRejected,
            "_audit": self.audit,
            "_FIREPLACE": None,
        }
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), host_http.make_handler(self.host)
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(
        self, method, path, body=None, *, authorized=True, headers=None
    ) -> tuple[int, dict[str, str], bytes]:
        self.audited.clear()
        values = dict(headers or {})
        if authorized:
            values["X-HA-Host-Token"] = "contract-host-token"
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=3
        )
        try:
            connection.request(method, path, body=body, headers=values)
            response = connection.getresponse()
            result = response.status, dict(response.getheaders()), response.read()
            self.assertTrue(self.audited.wait(1), "HTTP route audit did not complete")
            return result
        finally:
            connection.close()

    def test_phone_routes_keep_existing_token_boundary(self) -> None:
        status, _, body = self.request("POST", "/kodi/cast", b"{}", authorized=False)
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"], "forbidden")
        self.action.assert_not_called()

    def test_all_phone_get_and_event_routes_require_the_existing_token(self) -> None:
        for method, route, payload in (
            ("GET", "/kodi/cast/capabilities", None),
            ("GET", "/kodi/cast/manifest?request_id=contract-request", None),
            ("POST", "/kodi/cast/event", b"{}"),
        ):
            with self.subTest(route=route):
                handler = Mock()
                self.host["ROUTES"][(method, route.split("?", 1)[0])] = handler
                for headers in ({}, {"X-HA-Host-Token": "wrong-token"}):
                    status, _, body = self.request(
                        method, route, payload, authorized=False, headers=headers
                    )
                    self.assertEqual(status, 403)
                    self.assertEqual(json.loads(body)["error"], "forbidden")
                    handler.assert_not_called()

    def test_capabilities_acknowledges_unbound_state_without_claiming_ready(
        self,
    ) -> None:
        status, _, body = self.request("GET", "/kodi/cast/capabilities")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "protocol": 1, "ready": False})

    def test_expected_guard_rejection_has_safe_machine_envelope(self) -> None:
        self.action.side_effect = CastRejected("queue_parent_superseded")
        status, _, body = self.request("POST", "/kodi/cast", b"{}")
        self.assertEqual(status, 409)
        self.assertEqual(
            json.loads(body),
            {"ok": False, "protocol": 1, "error": "queue_parent_superseded"},
        )

    def test_unstructured_rejection_does_not_expose_provider_payload(self) -> None:
        for reason in (
            "https://private-provider.test/?secret=fixture",
            "authorization: fixture\nresponse: private-provider",
            "private_provider" * 20,
        ):
            with self.subTest(reason=reason):
                self.action.side_effect = CastRejected(reason)
                status, _, body = self.request("POST", "/kodi/cast", b"{}")
                self.assertEqual(status, 409)
                self.assertEqual(
                    json.loads(body),
                    {"ok": False, "protocol": 1, "error": "cast_rejected"},
                )

    def test_unknown_phone_error_does_not_expose_provider_payload(self) -> None:
        self.action.side_effect = RuntimeError("private-signed-provider-url")
        status, _, body = self.request("POST", "/kodi/cast", b"{}")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["error"], "cast_unavailable")
        self.assertNotIn(b"private-signed", body)

    def test_oversized_phone_body_is_rejected_before_route(self) -> None:
        for length in ("32769", "-1", "not-an-integer"):
            with self.subTest(length=length):
                status, _, _ = self.request(
                    "POST", "/kodi/cast", b"{}", headers={"Content-Length": length}
                )
                self.assertEqual(status, 409)
                self.action.assert_not_called()

    def test_phone_body_must_be_one_json_object(self) -> None:
        for body in (b"[]", b"{", b""):
            with self.subTest(body=body):
                status, _, _ = self.request("POST", "/kodi/cast", body)
                self.assertEqual(status, 409)
        self.action.assert_not_called()

    def test_cast_manifest_is_dash_and_not_cached_or_audited_with_query(self) -> None:
        status, headers, body = self.request(
            "GET", "/kodi/cast/manifest?request_id=contract-request"
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/dash+xml")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(body, b"<MPD/>")
        self.assertEqual(self.audit.call_args.kwargs["route"], "/kodi/cast/manifest")
        self.assertNotIn("contract-request", repr(self.audit.call_args))

    def test_existing_nonobject_body_error_contract_is_preserved(self) -> None:
        status, _, _ = self.request("POST", "/legacy", b"[]")
        self.assertEqual(status, 500)
        self.action.assert_not_called()

    def test_airplay_has_exact_top_level_response_and_existing_authentication(
        self,
    ) -> None:
        identity = "0123456789abcdef"
        self.action.return_value = {"status": "pending", "session_id": identity}
        payload = json.dumps(
            {
                "operation": "start",
                "session_id": identity,
                "url": f"http://127.0.0.1:8798/airplay/{identity}.ts",
            }
        )
        status, _, body = self.request("POST", "/kodi/airplay", payload)
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body), {"ok": True, "status": "pending", "session_id": identity}
        )
        self.action.assert_called_once_with(json.loads(payload))
        self.action.reset_mock()
        status, _, _ = self.request("POST", "/kodi/airplay", payload, authorized=False)
        self.assertEqual(status, 403)
        self.action.assert_not_called()
