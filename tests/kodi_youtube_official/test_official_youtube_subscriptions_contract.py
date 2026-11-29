# Copyright (C) 2026 alex-mextner
"""Exercise real subscription routing and TV browse parsing without account data."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import os
import tempfile
import unittest
import zipfile
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.request import urlopen

_SPEC = importlib.util.spec_from_file_location(
    "youtube_recommendation_fixture",
    Path(__file__).with_name("test_official_youtube_recommendations_contract.py"),
)
if _SPEC is None or _SPEC.loader is None:
    message = "Recommendation fixture is unavailable"
    raise ImportError(message)
fixture = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fixture)
repair = fixture.repair
SPECIALS = fixture.PREFIX + "youtube/helper/yt_specials.py"
SPECIALS_HASHES = {
    "b98a3622b79c469918c18d249e0c51842b07913389cf5f790991c29749569e56",
    "60d2ef1c156fd810abbfa1bd61802ca9631d5a312ba2432ca9650d99fa384558",
}


def surface(rows: list[tuple[str, list[str | None]]]) -> dict[str, Any]:
    """Model a public TV shelf shape with invented titles and identifiers."""
    return {
        "tvSurfaceContentRenderer": {
            "content": {
                "sectionListRenderer": {
                    "contents": [
                        {
                            "shelfRenderer": {
                                "content": {
                                    "horizontalListRenderer": {
                                        "items": [
                                            fixture.tile(video, channels)
                                            for video, channels in rows
                                        ],
                                        "continuations": [
                                            {
                                                "nextContinuationData": {
                                                    "continuation": "fixture-next"
                                                }
                                            }
                                        ],
                                    }
                                }
                            }
                        }
                    ]
                }
            }
        }
    }


def nested_response(rows: list[tuple[str, list[str | None]]]) -> dict[str, Any]:
    """Place the current subscription feed behind a secondary-navigation tab."""
    return {
        "contents": {
            "tvBrowseRenderer": {
                "content": {
                    "tvSecondaryNavRenderer": {
                        "sections": [
                            {"tvSecondaryNavSectionRenderer": {"tabs": []}},
                            {
                                "tvSecondaryNavSectionRenderer": {
                                    "tabs": [
                                        {"tabRenderer": {"selected": False}},
                                        {
                                            "tabRenderer": {
                                                "selected": True,
                                                "content": surface(rows),
                                            }
                                        },
                                    ]
                                }
                            },
                        ]
                    }
                }
            }
        }
    }


class SubscriptionContract(unittest.TestCase):
    """Require the real UI route to keep the saved TV login and continuation."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.temporary = tempfile.TemporaryDirectory(
            prefix="youtube-subscriptions-contract-"
        )
        configured = os.environ.get("KODI_YOUTUBE_SUBSCRIPTIONS_ZIP")
        if configured:
            archive_path = Path(configured)
        else:
            archive_path = Path(cls.temporary.name) / "upstream.zip"
            with urlopen(repair.UPSTREAM_URL, timeout=30) as response:  # noqa: S310 - pinned public source, then exact checksum.
                raw = response.read(2_097_153)
            if (
                len(raw) > 2_097_152
                or hashlib.sha256(raw).hexdigest() != repair.UPSTREAM_SHA256
            ):
                message = "Upstream release size or checksum mismatch"
                raise ValueError(message)
            archive_path.write_bytes(raw)
            output = Path(cls.temporary.name) / "candidate"
            receipt = repair.build(archive_path, output)
            archive_path = output / receipt["artifact_name"]
        cls.upstream = fixture.load_upstream(archive_path)
        with zipfile.ZipFile(archive_path) as archive:
            raw = archive.read(SPECIALS)
        if hashlib.sha256(raw).hexdigest() not in SPECIALS_HASHES:
            message = "Unrecognized upstream subscriptions helper"
            raise ValueError(message)
        definitions = [
            node
            for node in ast.parse(raw).body
            if isinstance(node, ast.FunctionDef)
            and node.name in {"_process_recommendations", "_process_my_subscriptions"}
        ]
        namespace = {
            "partial": partial,
            "v3": SimpleNamespace(
                response_to_items=lambda _provider, _context, data, **_kw: data["items"]
            ),
            "CONTENT": SimpleNamespace(VIDEO_CONTENT="videos"),
            "PATHS": SimpleNamespace(
                MY_SUBSCRIPTIONS="/subscriptions", MY_SUBSCRIPTIONS_FILTERED="/filtered"
            ),
            "PAGE": "page",
            "HIDE_FOLDERS": "hide_folders",
        }
        code = compile(
            ast.Module(body=definitions, type_ignores=[]),
            "pinned-upstream/subscriptions",
            "exec",
        )
        exec(code, namespace)  # noqa: S102 - exact source hashes; only external Kodi boundaries replaced.
        cls.process = staticmethod(namespace["_process_my_subscriptions"])

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temporary.cleanup()

    def route(
        self,
        payload: dict[str, Any],
        *,
        api_available: bool = False,
        logged_in: bool = True,
        page: str | None = None,
        **route_options: Any,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        filtered = route_options.get("filtered", False)
        feed_type = route_options.get("feed_type")
        client = self.upstream.data()
        client.logged_in = logged_in
        client.v3_api_available = lambda: api_available
        calls = []
        legacy_calls = []

        def api_request(*args: object, **kwargs: Any) -> dict[str, Any]:
            calls.append({"args": args, **kwargs})
            return payload

        def legacy(**kwargs: Any) -> dict[str, Any]:
            legacy_calls.append(kwargs)
            return {
                "kind": "youtube#videoListResponse",
                "items": [{"id": "legacy-feed"}]
                if api_available
                or not logged_in
                or filtered
                or feed_type in {"shorts", "live"}
                else [],
            }

        def cache_run(function: Any, _ttl: int, **kwargs: Any) -> dict[str, Any]:
            kwargs.pop("_refresh", None)
            return function(**kwargs)

        client.api_request = api_request
        client.get_my_subscriptions = legacy
        params = {"hide_folders": True, "page_token": page}
        context = SimpleNamespace(
            refresh_requested=lambda: False,
            get_params=lambda: params,
            get_param=lambda name, default=None: params.get(name, default),
            get_function_cache=lambda: SimpleNamespace(ONE_HOUR=3600, run=cache_run),
            get_ui=lambda: SimpleNamespace(
                create_progress_dialog=lambda **_kwargs: nullcontext(None)
            ),
            localize=lambda value: value,
        )
        result, options = self.process(
            SimpleNamespace(CONTENT_TYPE="content"),
            context,
            client,
            filtered=filtered,
            feed_type=feed_type,
        )
        self.assertEqual(options["content"]["content_type"], "videos")
        return result, calls, legacy_calls

    def test_missing_api_key_routes_authenticated_subscriptions(self) -> None:
        result, calls, legacy = self.route(
            nested_response([("video-one", ["UCfixture"])])
        )
        self.assertEqual([item["id"] for item in result], ["video-one"])
        self.assertFalse(legacy)
        self.assertEqual(calls[0]["args"], ("tv", "POST"))
        self.assertEqual(calls[0]["post_data"]["browseId"], "FEsubscriptions")
        self.assertTrue(calls[0]["do_auth"])

    def test_subscription_continuation_keeps_server_token(self) -> None:
        payload = {
            "continuationContents": {
                "horizontalListContinuation": {
                    "items": [fixture.tile("video-next", ["UCfixture"])],
                    "continuations": [
                        {"nextContinuationData": {"continuation": "fixture-later"}}
                    ],
                }
            }
        }
        result, calls, _legacy = self.route(payload, page="fixture-next")
        self.assertEqual([item["id"] for item in result], ["video-next"])
        self.assertEqual(calls[0]["post_data"]["continuation"], "fixture-next")

    def test_older_subscription_shelf_remains_compatible(self) -> None:
        payload = {
            "contents": {
                "tvBrowseRenderer": {"content": surface([("video-old", ["UCfixture"])])}
            }
        }
        result, _calls, _legacy = self.route(payload)
        self.assertEqual([item["id"] for item in result], ["video-old"])

    def test_inactive_tabs_and_absent_channel_do_not_hide_the_feed(self) -> None:
        result, _calls, _legacy = self.route(
            nested_response([("video-no-channel", [None])])
        )
        self.assertEqual([item["id"] for item in result], ["video-no-channel"])
        self.assertIsNone(result[0]["snippet"]["channelId"])

    def test_existing_personal_api_keeps_original_rss_route(self) -> None:
        result, calls, legacy = self.route({}, api_available=True)
        self.assertEqual(result, [{"id": "legacy-feed"}])
        self.assertFalse(calls)
        self.assertEqual(len(legacy), 1)

    def test_signed_out_bookmarks_keep_original_route(self) -> None:
        result, calls, legacy = self.route({}, logged_in=False)
        self.assertEqual(result, [{"id": "legacy-feed"}])
        self.assertFalse(calls)
        self.assertEqual(len(legacy), 1)

    def test_specialized_filters_keep_original_route(self) -> None:
        for kwargs in (
            {"filtered": True},
            {"feed_type": "shorts"},
            {"feed_type": "live"},
        ):
            with self.subTest(kwargs=kwargs):
                result, calls, legacy = self.route({}, **kwargs)
                self.assertEqual(result, [{"id": "legacy-feed"}])
                self.assertFalse(calls)
                self.assertEqual(len(legacy), 1)
