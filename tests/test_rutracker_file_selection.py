"""Home Assistant file actions preserve exact selection before starting."""

import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import voluptuous as vol
from homeassistant.core import HomeAssistant

from custom_components import rutracker_transmission as integration

if __package__:
    from .test_rutracker_search import load_search_code
else:
    from test_rutracker_search import load_search_code


class FileActionsTests(unittest.IsolatedAsyncioTestCase):
    """Check exact file selection and confirmation before playback starts."""

    async def test_select_files_checks_confirmation_before_start(self) -> None:
        module = load_search_code()
        calls = []
        wanted = [True, True, True]

        async def rpc(_hass, _session, method, params=None) -> dict[str, Any]:
            calls.append((method, params))
            if method == "torrent_get":
                return {
                    "result": {
                        "torrents": [
                            {
                                "id": 4,
                                "files": [
                                    {"name": "one.mkv"},
                                    {"name": "two.mkv"},
                                    {"name": "three.mkv"},
                                ],
                                "fileStats": [{"wanted": flag} for flag in wanted],
                            }
                        ]
                    }
                }
            if method == "torrent_set":
                wanted[:] = [True, False, True]
            return {"result": {}}

        module._transmission_rpc = rpc
        module.async_get_clientsession = lambda _hass: object()
        result = await module._handle_select_files(
            SimpleNamespace(data={module.DOMAIN: {}}),
            SimpleNamespace(data={"torrent_id": 4, "wanted": [2, 0], "start": True}),
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["wanted"], [0, 2])
        self.assertEqual(
            [method for method, _ in calls],
            [
                "torrent_get",
                "torrent_stop",
                "torrent_set",
                "torrent_get",
                "torrent_start",
            ],
        )
        self.assertEqual(
            calls[2][1], {"ids": [4], "files_wanted": [0, 2], "files_unwanted": [1]}
        )

    async def test_unknown_file_returns_failure_without_mutation(self) -> None:
        module = load_search_code()
        calls = []

        async def rpc(_hass, _session, method, _params=None) -> dict[str, Any]:
            calls.append(method)
            return {
                "result": {
                    "torrents": [
                        {
                            "id": 4,
                            "files": [{"name": "one.mkv"}],
                            "fileStats": [{"wanted": True}],
                        }
                    ]
                }
            }

        module._transmission_rpc = rpc
        module.async_get_clientsession = lambda _hass: object()
        result = await module._handle_select_files(
            SimpleNamespace(data={module.DOMAIN: {}}),
            SimpleNamespace(data={"torrent_id": 4, "wanted": [9], "start": True}),
        )
        self.assertFalse(result["ok"])
        self.assertEqual(calls, ["torrent_get"])

    async def test_selection_holds_the_lock_until_optional_start_finishes(self) -> None:
        module = load_search_code()
        hass = SimpleNamespace(data={module.DOMAIN: {}})
        state = SimpleNamespace(wanted=[True, True], running=False)
        calls = []
        starting, release = asyncio.Event(), asyncio.Event()

        async def rpc(_hass, _session, method, params=None) -> dict[str, Any]:
            calls.append((method, params))
            if method == "torrent_get":
                return {
                    "result": {
                        "torrents": [
                            {
                                "id": 4,
                                "files": [{"name": "one.mkv"}, {"name": "two.mkv"}],
                                "fileStats": [
                                    {"wanted": value} for value in state.wanted
                                ],
                            }
                        ]
                    }
                }
            if method == "torrent_stop":
                state.running = False
            elif method == "torrent_set":
                state.wanted = [index in params["files_wanted"] for index in range(2)]
            elif method == "torrent_start":
                starting.set()
                await release.wait()
                state.running = True
            return {"result": {}}

        module._transmission_rpc = rpc
        module.async_get_clientsession = lambda _hass: object()
        tasks = [
            asyncio.create_task(
                module._handle_select_files(
                    hass,
                    SimpleNamespace(
                        data={"torrent_id": 4, "wanted": [0], "start": True}
                    ),
                )
            )
        ]
        try:
            await asyncio.wait_for(starting.wait(), 1)
            tasks.append(
                asyncio.create_task(
                    module._handle_select_files(
                        hass,
                        SimpleNamespace(
                            data={"torrent_id": 4, "wanted": [1], "start": False}
                        ),
                    )
                )
            )
            await asyncio.sleep(0)
            self.assertFalse(tasks[1].done())
            self.assertEqual(len(calls), 5)
        finally:
            release.set()
            first, second = await asyncio.gather(*tasks)
        self.assertTrue(first["ok"] and second["ok"])
        self.assertEqual((first["wanted"], first["started"]), ([0], True))
        self.assertEqual((second["wanted"], second["started"]), ([1], False))
        self.assertEqual(state.wanted, [False, True])
        self.assertFalse(state.running)
        self.assertEqual(
            [method for method, _ in calls],
            [
                "torrent_get",
                "torrent_stop",
                "torrent_set",
                "torrent_get",
                "torrent_start",
                "torrent_get",
                "torrent_stop",
                "torrent_set",
                "torrent_get",
            ],
        )


class RegisteredFileSelectionTests(unittest.IsolatedAsyncioTestCase):
    """Validate indices through the real Home Assistant service registration."""

    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="file-selection-services-")
        self.addCleanup(self.temp.cleanup)
        self.hass = HomeAssistant(self.temp.name)
        self.addAsyncCleanup(self.hass.async_stop)
        with patch.object(integration.discovery, "async_load_platform", AsyncMock()):
            await integration.async_setup(self.hass, {integration.DOMAIN: {}})

    async def test_registered_schema_rejects_boolean_and_fractional_indices(
        self,
    ) -> None:
        with patch.object(
            integration, "_handle_select_files", AsyncMock(return_value={"ok": True})
        ) as handler:
            for value in (True, False, -0.5, 0.5, 1.5, None, "0.5"):
                with self.subTest(value=value), self.assertRaises(vol.Invalid):
                    await self.hass.services.async_call(
                        integration.DOMAIN,
                        "select_files",
                        {"torrent_id": 4, "wanted": [value]},
                        blocking=True,
                        return_response=True,
                    )
            handler.assert_not_awaited()

    async def test_registered_schema_preserves_whole_number_inputs(self) -> None:
        with patch.object(
            integration, "_handle_select_files", AsyncMock(return_value={"ok": True})
        ) as handler:
            result = await self.hass.services.async_call(
                integration.DOMAIN,
                "select_files",
                {"torrent_id": 4, "wanted": [0, 1.0, "2"]},
                blocking=True,
                return_response=True,
            )
        self.assertTrue(result["ok"])
        self.assertEqual(handler.await_args.args[1].data["wanted"], [0, 1, 2])


if __name__ == "__main__":
    unittest.main()
