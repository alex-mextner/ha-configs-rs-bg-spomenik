"""Local daemon witnesses stay bound to direct local HTTP transport."""

# Preserve nonpackage unittest discovery and actual unittest assertions.
# ruff: noqa: PT009, PT027, INP001
import importlib.util
import io
import json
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
        self.requests: list[urllib.request.Request] = []

    def http_open(self, request: urllib.request.Request) -> urllib.response.addinfourl:
        """Return a bounded synthetic HTTP response from the final handler."""
        self.hosts.append(request.host)
        self.requests.append(request)
        headers = Message()
        status = 200
        if self.redirect and len(self.hosts) == 1:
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
        """Load the actual bridge and its sibling runtime modules."""
        spec = importlib.util.spec_from_file_location(
            "local_rpc_transport_tests",
            ROOT / "scripts/host/ha-host-actions.py",
        )
        if spec is None or spec.loader is None:
            message = "fixture_module_unavailable"
            raise ImportError(message)
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def request(self, *, bound: bool, redirect: bool = False) -> list[str]:
        """Record the real RPC transport with every socket operation forbidden."""
        hosts = []
        recorder = RecordingHandler(hosts, redirect=redirect)
        real_build = urllib.request.build_opener
        environ = {"http_proxy": "http://fixture-proxy.invalid:8181", "no_proxy": ""}
        with (
            patch.dict(os.environ, environ, clear=True),
            patch.object(
                self.host,
                "TRANSMISSION_RPC_URL",
                "http://127.0.0.1:9091/transmission/rpc",
            ),
            patch.object(self.host, "TRANSMISSION_RPC_USERNAME", ""),
            patch.object(self.host, "TRANSMISSION_RPC_PASSWORD", ""),
            patch.object(
                self.host,
                "_transmission_daemon_epoch",
                return_value="fixture-daemon",
            ),
            patch.object(urllib.request, "_opener", None),
            patch.object(
                urllib.request,
                "build_opener",
                side_effect=lambda *handlers: real_build(*handlers, recorder),
            ),
            patch.object(
                socket,
                "getaddrinfo",
                side_effect=AssertionError("unexpected_dns"),
            ),
            patch.object(
                socket,
                "create_connection",
                side_effect=AssertionError("unexpected_socket"),
            ),
        ):
            if redirect:
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    self._invoke_rpc(bound=bound)
                self.assertEqual(raised.exception.code, 302)
                raised.exception.close()
            else:
                result = self._invoke_rpc(bound=bound)
                self.assertEqual(result["result"], "success")
        if bound:
            self.assertEqual(len(recorder.requests), 1)
            sent = recorder.requests[0]
            self.assertEqual(sent.get_method(), "POST")
            self.assertEqual(
                sent.get_header("X-transmission-session-id"),
                "fixture-session",
            )
            self.assertEqual(
                json.loads(sent.data),
                {"method": "torrent-stop", "arguments": {"ids": [7]}},
            )
        return hosts

    def _invoke_rpc(self, *, bound: bool) -> dict[str, object]:
        """Exercise the actual bridge caller and its bound_rpc -> rpc chain."""
        if bound:
            current = {
                "id": 7,
                "_daemon_epoch": "fixture-daemon",
                "_rpc_session": "fixture-session",
            }
            return self.host.transmission_bound_rpc(
                "torrent-stop",
                {"ids": [7]},
                current,
            )
        return self.host.transmission_rpc("session-get", timeout=1)

    def test_snapshots_ignore_ambient_http_proxy(self) -> None:
        """A read uses the configured endpoint despite an ambient proxy."""
        self.assertEqual(self.request(bound=False), ["127.0.0.1:9091"])

    def test_bound_mutations_ignore_ambient_http_proxy(self) -> None:
        """The verified numeric instance stays on its direct endpoint."""
        self.assertEqual(self.request(bound=True), ["127.0.0.1:9091"])

    def test_bound_redirect_cannot_reach_a_second_daemon(self) -> None:
        """The real bound caller cannot forward its session to a redirect host."""
        self.assertEqual(self.request(bound=True, redirect=True), ["127.0.0.1:9091"])
