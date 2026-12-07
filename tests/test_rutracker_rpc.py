"""Transmission 4.1 beta still requires the legacy RPC request envelope."""

import json
import unittest
from types import SimpleNamespace
from typing import Any, ClassVar, Self

if __package__:
    from .test_rutracker_search import load_search_code
else:
    from test_rutracker_search import load_search_code


class Response:
    """Provide one controlled asynchronous Transmission response."""

    status = 200
    headers: ClassVar[dict[str, str]] = {}

    def __init__(self, value) -> None:
        self.value = value

    async def __aenter__(self) -> Self:
        """Return the controlled response within its request context."""
        return self

    async def __aexit__(self, *args: object) -> None:
        """Finish the context without suppressing request errors."""

    async def text(self) -> str:
        return json.dumps(self.value)


class RPCBoundary:
    """Capture outgoing JSON and return the configured RPC response."""

    def __init__(self, value) -> None:
        self.value, self.sent = value, []

    def post(self, url, **kwargs: Any) -> Response:
        self.sent.append(kwargs["json"])
        return Response(self.value)


class RPCCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    """Keep legacy RPC envelopes and reject unacknowledged torrent additions."""

    def setUp(self) -> None:
        self.module = load_search_code()
        self.hass = SimpleNamespace(
            data={
                "rutracker_transmission": {
                    "config": {
                        "host": "127.0.0.1",
                        "port": 9091,
                        "path": "/transmission/rpc",
                    }
                }
            }
        )

    async def test_request_preserves_legacy_field_spelling(self) -> None:
        boundary = RPCBoundary({"result": "success", "arguments": {"torrents": []}})
        response = await self.module._transmission_rpc(
            self.hass,
            boundary,
            "torrent_get",
            {"fields": ["id", "fileStats", "downloadDir", "percentDone"], "ids": [4]},
        )
        self.assertEqual(
            boundary.sent,
            [
                {
                    "method": "torrent-get",
                    "arguments": {
                        "fields": ["id", "fileStats", "downloadDir", "percentDone"],
                        "ids": [4],
                    },
                }
            ],
        )
        self.assertEqual(self.module._rpc_payload(response), {"torrents": []})

    async def test_set_argument_mapping_does_not_change_camel_case_arguments(
        self,
    ) -> None:
        boundary = RPCBoundary({"result": "success", "arguments": {}})
        await self.module._transmission_rpc(
            self.hass,
            boundary,
            "torrent_set",
            {
                "ids": [4],
                "files_wanted": [0],
                "files_unwanted": [1],
                "downloadLimited": True,
            },
        )
        self.assertEqual(
            boundary.sent[0]["arguments"],
            {
                "ids": [4],
                "files-wanted": [0],
                "files-unwanted": [1],
                "downloadLimited": True,
            },
        )

    async def test_no_method_name_is_a_failure(self) -> None:
        with self.assertRaises(RuntimeError):
            await self.module._transmission_rpc(
                self.hass,
                RPCBoundary({"arguments": -1, "result": "no method name"}),
                "torrent_get",
                {"fields": ["id"]},
            )

    async def test_add_requires_actual_torrent_acknowledgment(self) -> None:
        async def rpc(*_args: object) -> dict[str, Any]:
            return {"result": "success", "arguments": {}}

        self.module._transmission_rpc = rpc
        self.module.async_get_clientsession = lambda _hass: object()
        result = await self.module._handle_add(
            self.hass,
            SimpleNamespace(
                data={"magnet": "magnet:?xt=urn:btih:" + "a" * 40, "paused": True}
            ),
        )
        self.assertFalse(result["ok"])

    async def test_add_rejects_empty_torrent_hash(self) -> None:
        async def rpc(*_args: object) -> dict[str, Any]:
            return {
                "result": "success",
                "arguments": {"torrent-added": {"id": 4, "hashString": ""}},
            }

        self.module._transmission_rpc = rpc
        self.module.async_get_clientsession = lambda _hass: object()
        result = await self.module._handle_add(
            self.hass,
            SimpleNamespace(
                data={"magnet": "magnet:?xt=urn:btih:" + "a" * 40, "paused": True}
            ),
        )
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
