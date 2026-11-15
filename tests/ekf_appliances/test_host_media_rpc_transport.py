"""Local daemon witnesses stay bound to direct local HTTP transport."""

# Preserve nonpackage unittest discovery and actual unittest assertions.
# ruff: noqa: PT009, PT027, INP001
import importlib.util
import io
import os
import socket
import unittest
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


class RecordingHandler(urllib.request.HTTPHandler):
    """Intercept the actual request after stdlib proxy and redirect processing."""

    def __init__(self, hosts: list[str], *, redirect: bool = False) -> None:
        """Retain destinations without making a socket or resolving any host."""
        super().__init__()
        self.hosts = hosts
        self.redirect = redirect

    def http_open(self, request: urllib.request.Request) -> urllib.response.addinfourl:
        """Return a bounded synthetic HTTP response from the final handler."""
        self.hosts.append(request.host)
        headers = Message()
        status = 200
        if self.redirect:
            headers["Location"] = "http://unexpected.invalid:9091/transmission/rpc"
            status = 302
        response = urllib.response.addinfourl(
            io.BytesIO(b'{"result":"success","arguments":{}}'),
            headers,
            request.full_url,
            status,
        )
        response.msg = "Fixture"
        return response


class LocalRpcTransportTests(unittest.TestCase):
    """Observe effective destinations with ambient proxies enabled."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "local_rpc_transport_tests", ROOT / "scripts/host/ha_kodi_media_torrents.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture_module_unavailable"
            raise ImportError(message)
        cls.transport = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.transport)

    def request(self, *, bound: bool, redirect: bool = False) -> list[str]:
        hosts = []
        recorder = RecordingHandler(hosts, redirect=redirect)
        real_build = urllib.request.build_opener
        environ = {"http_proxy": "http://fixture-proxy.invalid:8181", "no_proxy": ""}
        request = urllib.request.Request(
            "http://127.0.0.1:9091/transmission/rpc", data=b"{}"
        )
        with (
            patch.dict(os.environ, environ, clear=True),
            patch.object(urllib.request, "_opener", None),
            patch.object(
                urllib.request,
                "build_opener",
                side_effect=lambda *handlers: real_build(*handlers, recorder),
            ),
            patch.object(
                socket, "getaddrinfo", side_effect=AssertionError("unexpected_dns")
            ),
            patch.object(
                socket,
                "create_connection",
                side_effect=AssertionError("unexpected_socket"),
            ),
        ):
            if redirect:
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    self.transport._transmission_response(request, 1, bound=bound)
                raised.exception.close()
            else:
                result = self.transport._transmission_response(request, 1, bound=bound)
                self.assertEqual(result["result"], "success")
        return hosts

    def test_snapshots_ignore_ambient_http_proxy(self) -> None:
        self.assertEqual(self.request(bound=False), ["127.0.0.1:9091"])

    def test_bound_mutations_ignore_ambient_http_proxy(self) -> None:
        self.assertEqual(self.request(bound=True), ["127.0.0.1:9091"])

    def test_bound_redirect_cannot_reach_a_second_daemon(self) -> None:
        self.assertEqual(self.request(bound=True, redirect=True), ["127.0.0.1:9091"])
