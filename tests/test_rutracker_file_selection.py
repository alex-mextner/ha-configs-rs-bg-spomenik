"""Home Assistant file actions preserve exact selection before starting."""

import unittest
from types import SimpleNamespace
from typing import Any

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
            SimpleNamespace(),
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
            SimpleNamespace(),
            SimpleNamespace(data={"torrent_id": 4, "wanted": [9], "start": True}),
        )
        self.assertFalse(result["ok"])
        self.assertEqual(calls, ["torrent_get"])


if __name__ == "__main__":
    unittest.main()
