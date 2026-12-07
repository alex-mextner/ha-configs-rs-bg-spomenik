# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 alex-mextner
"""Verify normal password admission through the actual UxPlay HTTP endpoint."""

from __future__ import annotations

import functools
import hashlib
import http.client
import plistlib
import threading
import urllib.request
import uuid
from typing import TYPE_CHECKING, override

from test_hls_native import AssetHandler, HlsHarness, make_uri_fixture

if TYPE_CHECKING:
    from pathlib import Path

_PASSWORD = "airplay-native-fixture"  # noqa: S105 - public, isolated CI credential


def digest(value: str) -> str:
    """Calculate the MD5 digest required by the receiver's legacy HTTP protocol."""
    return hashlib.md5(value.encode()).hexdigest()  # noqa: S324 - AirPlay RFC 2617 compatibility


class ObservedAssetHandler(AssetHandler):
    """Observe source access before serving the ordinary fixture media."""

    def __init__(
        self,
        *args: object,
        folder: Path,
        requested: threading.Event,
        **kwargs: object,
    ) -> None:
        self.requested = requested
        super().__init__(*args, folder=folder, **kwargs)

    @override
    def do_GET(self) -> None:
        """Record both GET and the inherited HEAD path."""
        self.requested.set()
        super().do_GET()


class HlsPasswordTests(HlsHarness):
    """Use one normal challenge/response exchange, then decode admitted video."""

    UXPLAY_ARGS: tuple[str, ...] = ("-pw", _PASSWORD)

    def test_password_challenge_precedes_fetch_and_playback(self) -> None:
        source = make_uri_fixture(self.folder)
        requested = threading.Event()
        self.assets.RequestHandlerClass = functools.partial(
            ObservedAssetHandler, folder=self.folder, requested=requested
        )
        body = plistlib.dumps(
            {
                "uuid": str(uuid.uuid4()),
                "Content-Location": (
                    f"http://127.0.0.1:{self.assets.server_port}/{source.name}"
                    "?signed_fixture=private_source_marker"
                ),
                "Start-Position-Seconds": 0.0,
            },
            fmt=plistlib.FMT_BINARY,
        )
        headers = {
            "X-Apple-Session-ID": self.session,
            "User-Agent": "AirPlay/1005.13.1",
            "Content-Type": "application/x-apple-binary-plist",
        }
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.airplay_port, timeout=4
        )
        self.addCleanup(connection.close)
        connection.connect()
        transport = connection.sock
        self.assertIsNotNone(transport)

        connection.request("POST", "/play", body, headers)
        response = connection.getresponse()
        self.assertEqual(response.status, 401)
        self.assertEqual(
            response.read(int(response.getheader("Content-Length", "0"))), b""
        )
        challenge = response.getheader("WWW-Authenticate", "")
        self.assertTrue(challenge.startswith("Digest "), challenge)
        self.assertIs(connection.sock, transport)
        self.assertFalse(
            requested.wait(0.2), "Source fetched before password admission"
        )
        self.assertEqual(
            self.host.actions, [], "Host ownership changed before admission"
        )

        fields = urllib.request.parse_keqv_list(
            urllib.request.parse_http_list(challenge.removeprefix("Digest "))
        )
        self.assertEqual(fields["realm"], "AirPlay")
        self.assertNotIn("qop", fields)
        realm, nonce = fields["realm"], fields["nonce"]
        username = "AirPlay"
        proof = digest(
            f"{digest(f'{username}:{realm}:{_PASSWORD}')}:{nonce}:{digest('POST:/play')}"
        )
        headers["Authorization"] = (
            f'Digest username="{username}", realm="{realm}", nonce="{nonce}", '
            f'uri="/play", response="{proof}"'
        )
        connection.request("POST", "/play", body, headers)
        self.assertIs(connection.sock, transport)
        response = connection.getresponse()
        self.assertEqual(response.status, 200, self.log_path.read_text())
        # Pinned UxPlay omits framing for an empty successful control response.
        self.assertEqual(
            response.read(int(response.getheader("Content-Length", "0"))), b""
        )

        _, capture = self.capture()
        self.assertTrue(requested.is_set())
        self.assertEqual(
            len(
                [
                    action
                    for action in self.host.actions
                    if action["operation"] == "start"
                ]
            ),
            1,
        )
        self.host.release.set()
        self.assert_complete(capture, source)
