# Copyright (C) 2026 alex-mextner
"""Exercise real ResourceManager personal browsing without a personal Data API key."""

from __future__ import annotations

import importlib.util
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

_SPEC = importlib.util.spec_from_file_location(
    "youtube_recommendation_fixture",
    Path(__file__).with_name("test_official_youtube_recommendations_contract.py"),
)
if _SPEC is None or _SPEC.loader is None:
    message = "Recommendation fixture is unavailable"
    raise ImportError(message)
upstream = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(upstream)


class MemoryCache:
    """External cache boundary with the same batch/value shape as DataCache."""

    ONE_MONTH = 30 * 86400
    ONE_DAY = 86400
    ONE_MINUTE = 60

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def get_item(self, key: str, *, as_dict: bool = False) -> Any:
        value = self.values.get(key)
        return {"age": 0, "value": value} if value and as_dict else value

    def get_items(self, ids: Any, *_args: Any) -> dict[str, Any]:
        return {key: self.values[key] for key in ids if key in self.values}

    def set_items(self, values: dict[str, Any], **_kwargs: Any) -> None:
        self.values.update(values)


class FunctionCache:
    """Run the real requested function, replacing only persistence."""

    ONE_MONTH = 30 * 86400
    ONE_MINUTE = 60

    @staticmethod
    def run(function: Any, _lifetime: float, *args: Any, **kwargs: Any) -> Any:
        kwargs.pop("_refresh", None)
        return function(*args, **kwargs)


def load_contract(archive: Path) -> SimpleNamespace:
    """Keep both resource routing and the upstream authenticated browse parser."""
    trees = upstream.source_trees(archive)
    namespace: dict[str, Any] = {
        "range_type": range,
        "logging": upstream.FixtureLog(),
        "CHANNEL_ID": "channel_id",
    }
    parser = upstream.selected_class(
        trees["youtube/client/request_client.py"],
        "YouTubeRequestClient",
        {"BASE_URL", "V1_API_URL"},
        {"json_traverse"},
        namespace,
    )
    client = upstream.selected_class(
        trees["youtube/client/data_client.py"],
        "YouTubeDataClient",
        {"JSON_PATHS", "_VIRTUAL_LISTS"},
        {"get_browse_items", "get_playlist_items", "get_playlists_of_channel"},
        namespace,
    )
    client.json_traverse = parser.json_traverse
    client.V1_API_URL = parser.V1_API_URL
    manager = upstream.selected_class(
        trees["youtube/helper/resource_manager.py"],
        "ResourceManager",
        set(),
        {
            "get_playlist_items",
            "get_my_playlists",
            "get_related_playlists",
            "get_channels",
            "cache_data",
            "_list_batch",
        },
        namespace,
    )
    return SimpleNamespace(client=client, manager=manager)


def video_tile(content_id: str, playlist_id: str) -> dict[str, Any]:
    """Use actual TV tile fields, with only synthetic public fixture identities."""
    item = upstream.tile(content_id, ["UCfixture"])
    tile = item["tileRenderer"]
    tile["contentId"] = content_id
    tile["onSelectCommand"]["watchEndpoint"]["playlistId"] = playlist_id
    return item


def browse_response(browse_id: str, *, continuation: bool) -> dict[str, Any]:
    """Provide network responses in the existing grid/playlist layouts."""
    is_grid = browse_id in {"FEhistory", "FEplaylist_aggregation"}
    library = browse_id == "FEplaylist_aggregation"
    content_id = ("PLfixture" if library else "video") + ("B" if continuation else "A")
    items = [video_tile(content_id, browse_id.removeprefix("VL"))]
    next_data = (
        []
        if continuation
        else [{"nextContinuationData": {"continuation": "next-fixture"}}]
    )
    if continuation:
        key = "sectionListContinuation" if is_grid else "playlistVideoListContinuation"
        return {
            "continuationContents": {
                key: {
                    "items" if is_grid else "contents": items,
                    "continuations": next_data,
                }
            }
        }
    content = (
        {
            "gridRenderer": {"items": items},
            "sectionListRenderer": {"continuations": next_data},
        }
        if is_grid
        else {
            "twoColumnRenderer": {
                "rightColumn": {
                    "playlistVideoListRenderer": {
                        "contents": items,
                        "continuations": next_data,
                    }
                }
            }
        }
    )
    return {
        "contents": {
            "tvBrowseRenderer": {
                "content": {"tvSurfaceContentRenderer": {"content": content}}
            }
        }
    }


class PersonalResourceContract(unittest.TestCase):
    """Reproduce the actual native fallback paths, not a direct-client shortcut."""

    @classmethod
    def setUpClass(cls) -> None:
        configured = os.environ.get("KODI_YOUTUBE_PERSONAL_ZIP")
        if not configured:
            message = "Dedicated hosted contract archive is required"
            raise unittest.SkipTest(message)
        cls.loaded = load_contract(Path(configured))

    def fixture(
        self,
        *,
        api_available: bool = False,
        logged_in: bool = True,
        channel: str = "mine",
    ) -> SimpleNamespace:
        cache = MemoryCache()
        context = SimpleNamespace(
            refresh_requested=lambda: False,
            get_data_cache=lambda: cache,
            get_function_cache=FunctionCache,
            get_param=lambda name: channel if name == "channel_id" else None,
        )
        client = self.loaded.client()
        client._context = context
        client.logged_in = logged_in
        client.channel_id = "UCfixture"
        client.v3_api_available = lambda: api_available
        client.internet_available = lambda: True
        client.max_results = lambda: 50
        calls: list[dict[str, Any]] = []
        identifiers: list[str] = []

        def identifier(*, identifier: str) -> str:
            identifiers.append(identifier)
            return (
                "UCfixture"
                if identifier == "mine" or identifier.startswith("@")
                else identifier
            )

        client.get_channel_by_identifier = identifier

        def transport(*args: Any, **kwargs: Any) -> dict[str, Any]:
            row = {"args": args, **kwargs}
            calls.append(row)
            if kwargs.get("path") != "browse":
                if not api_available:
                    return {}
                return {
                    "kind": "youtube#playlistListResponse",
                    "items": [
                        {
                            "kind": "youtube#playlist",
                            "id": "PLlegacy",
                            "snippet": {
                                "title": "Existing API list",
                                "channelId": "UCfixture",
                            },
                        }
                    ],
                }
            browse_id = kwargs["post_data"]["browseId"]
            private = browse_id in {
                "FEhistory",
                "FEplaylist_aggregation",
                "VLWL",
                "VLLL",
                "VLPLprivate",
            }
            if private and kwargs.get("do_auth") is not True:
                return {}
            return browse_response(
                browse_id, continuation=bool(kwargs["post_data"].get("continuation"))
            )

        client.api_request = transport
        manager = self.loaded.manager()
        manager._client, manager._context = client, context
        manager._progress_dialog, manager._incognito = None, False
        manager.log = upstream.FixtureLog()
        return SimpleNamespace(
            manager=manager,
            client=client,
            cache=cache,
            calls=calls,
            identifiers=identifiers,
        )

    def assert_virtual(self, playlist_id: str, browse_id: str) -> None:
        fixture = self.fixture()
        result = fixture.manager.get_playlist_items(batch_id=(playlist_id, 0))
        self.assertTrue(
            result and result.get("items"), "Personal list must contain real items"
        )
        self.assertEqual(result["items"][0]["id"], "videoA")
        self.assertEqual(result["items"][0]["snippet"]["title"], "Title videoA")
        self.assertEqual(fixture.calls[0]["post_data"]["browseId"], browse_id)
        self.assertTrue(fixture.calls[0]["do_auth"] is True)

    def test_history_without_api_uses_existing_authenticated_history_handler(
        self,
    ) -> None:
        self.assert_virtual("HL", "FEhistory")

    def test_watch_later_without_api_keeps_authentication(self) -> None:
        self.assert_virtual("WL", "VLWL")

    def test_liked_videos_without_api_keeps_authentication(self) -> None:
        self.assert_virtual("LL", "VLLL")

    def test_personal_continuation_uses_server_token_and_authentication(self) -> None:
        fixture = self.fixture()
        first = fixture.manager.get_playlist_items(batch_id=("HL", 0))
        self.assertTrue(first and first.get("items"), "First history page is required")
        second = fixture.manager.get_playlist_items(
            batch_id=("HL", 0), page_token=first["nextPageToken"]
        )
        self.assertEqual(second["items"][0]["id"], "videoB")
        self.assertEqual(fixture.calls[-1]["post_data"]["continuation"], "next-fixture")
        self.assertTrue(fixture.calls[-1]["do_auth"] is True)
        self.assertFalse(second.get("nextPageToken"))

    def test_related_mine_metadata_does_not_call_unavailable_data_api(self) -> None:
        fixture = self.fixture()
        self.assertIsNone(fixture.manager.get_related_playlists("mine"))
        self.assertEqual(
            fixture.identifiers,
            [],
            "Unavailable Data API must not resolve mine before browsing",
        )

    def test_mine_library_without_api_uses_existing_authenticated_aggregation(
        self,
    ) -> None:
        fixture = self.fixture()
        result = fixture.manager.get_my_playlists("mine", "")
        self.assertTrue(
            result and result.get("items"),
            "Account playlist library must remain usable",
        )
        self.assertEqual(result["items"][0]["id"], "PLfixtureA")
        self.assertEqual(result["items"][0]["snippet"]["title"], "Title PLfixtureA")
        self.assertEqual(
            fixture.calls[0]["post_data"]["browseId"], "FEplaylist_aggregation"
        )
        self.assertTrue(fixture.calls[0]["do_auth"] is True)
        self.assertIn("PLfixtureA", fixture.cache.values)

    def test_mine_library_continuation_preserves_server_token(self) -> None:
        fixture = self.fixture()
        result = fixture.manager.get_my_playlists("mine", "next-fixture")
        self.assertTrue(
            result and result.get("items"), "Library continuation must contain items"
        )
        self.assertEqual(result["items"][0]["id"], "PLfixtureB")
        self.assertEqual(fixture.calls[0]["post_data"]["continuation"], "next-fixture")
        self.assertTrue(fixture.calls[0]["do_auth"] is True)

    def test_private_ordinary_playlist_fallback_uses_available_login(self) -> None:
        fixture = self.fixture()
        result = fixture.manager.get_playlist_items(batch_id=("PLprivate", 0))
        self.assertTrue(
            result and result.get("items"),
            "Private account playlist must remain readable",
        )
        self.assertTrue(fixture.calls[0]["do_auth"] is True)

    def test_public_playlist_remains_usable_without_login(self) -> None:
        fixture = self.fixture(logged_in=False, channel="UCother")
        result = fixture.manager.get_playlist_items(batch_id=("PLpublic", 0))
        self.assertEqual(result["items"][0]["id"], "videoA")
        self.assertTrue(fixture.calls[0]["do_auth"] is False)

    def test_logged_out_mine_never_sends_a_personal_request(self) -> None:
        fixture = self.fixture(logged_in=False)
        self.assertFalse(fixture.manager.get_playlist_items(batch_id=("HL", 0)))
        self.assertEqual(fixture.calls, [])

    def test_logged_out_mine_library_never_sends_a_personal_request(self) -> None:
        fixture = self.fixture(logged_in=False)
        self.assertIsNone(fixture.manager.get_my_playlists("mine", ""))
        self.assertEqual(fixture.calls, [])

    def test_other_channel_library_keeps_existing_missing_key_route(self) -> None:
        fixture = self.fixture(channel="UCother")
        self.assertIsNone(fixture.manager.get_my_playlists("UCother", ""))
        self.assertEqual(len(fixture.calls), 1)
        self.assertEqual(fixture.calls[0]["path"], "playlists")
        self.assertEqual(fixture.calls[0]["params"]["channelId"], "UCother")
        self.assertNotIn("post_data", fixture.calls[0])

    def test_other_channel_related_playlists_preserve_cached_metadata(self) -> None:
        fixture = self.fixture(channel="UCother")
        related = {"uploads": "UUfixture"}
        fixture.cache.values["UCother"] = {
            "contentDetails": {"relatedPlaylists": related}
        }
        self.assertEqual(fixture.manager.get_related_playlists("UCother"), related)
        self.assertEqual(fixture.identifiers, [])
        self.assertEqual(fixture.calls, [])

    def test_existing_data_api_library_contract_is_unchanged(self) -> None:
        fixture = self.fixture(api_available=True)
        result = fixture.manager.get_my_playlists("mine", "")
        self.assertEqual(result["items"][0]["id"], "PLlegacy")
        self.assertEqual(fixture.calls[0]["path"], "playlists")
        self.assertTrue(fixture.calls[0]["params"]["mine"] is True)

    def test_virtual_history_with_data_api_keeps_upstream_authentication(self) -> None:
        fixture = self.fixture(api_available=True)
        result = fixture.manager.get_playlist_items(batch_id=("HL", 0))
        self.assertEqual(result["items"][0]["id"], "videoA")
        self.assertEqual(fixture.calls[0]["post_data"]["browseId"], "FEhistory")
        self.assertTrue(fixture.calls[0]["do_auth"] is True)


if __name__ == "__main__":
    unittest.main()
