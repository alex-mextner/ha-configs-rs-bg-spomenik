"""Creation-bound queue intent, explicit bridge routing, and animated series."""

# Preserve nonpackage unittest discovery and real assertion contexts.
# ruff: noqa: INP001, PT009, PT027
from __future__ import annotations

import json
import runpy
import types
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Self
from unittest.mock import AsyncMock, Mock

load_subject = runpy.run_path(
    str(Path(__file__).with_name("test_rutracker_search_behavior.py"))
)["load_subject"]

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import TracebackType

CREATED_SESSION = "synthetic-created-session"
REPLACEMENT_SESSION = "synthetic-replacement-session"
CREATED_EPOCH = "00000000-0000-4000-8000-000000000001:123:456"
REPLACEMENT_EPOCH = "00000000-0000-4000-8000-000000000001:124:789"
TORRENT_HASH = "a" * 40


class RpcResponse:
    """Serve a prepared local response without opening a network connection."""

    def __init__(
        self,
        payload: dict[str, object],
        *,
        status: int = 200,
        session: str = "",
        on_text: Callable[[], None] | None = None,
    ) -> None:
        self.payload = payload
        self.status = status
        self.headers = {"X-Transmission-Session-Id": session} if session else {}
        self.on_text = on_text

    async def __aenter__(self) -> Self:
        """Return the prepared response."""
        return self

    async def __aexit__(
        self,
        _kind: type[BaseException] | None,
        _value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        """Close the prepared response without side effects."""

    async def read(self) -> bytes:
        return b""

    async def text(self) -> str:
        if self.on_text is not None:
            self.on_text()
        return json.dumps(self.payload)

    async def json(self) -> dict[str, object]:
        return self.payload


class CreationIntentTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the real consumer through explicit offline HTTP boundaries."""

    def setUp(self) -> None:
        self.m = load_subject()
        self.cfg = {
            self.m.CONF_HOST: "127.0.0.1",
            self.m.CONF_PORT: 9091,
            self.m.CONF_PATH: "/transmission/rpc",
            self.m.CONF_HOST_LOGIN_URL: "http://pc.example:8787/rutracker/login",
            self.m.CONF_HOST_ACTIONS_TOKEN: "synthetic-login-token",
            "media_bridge_url": "http://127.0.0.1:8787",
            "media_bridge_token": "synthetic-media-token",
        }
        self.hass = types.SimpleNamespace(
            data={
                self.m.DOMAIN: {
                    "config": self.cfg,
                    "transmission_session_id": CREATED_SESSION,
                    "cache": {
                        "rt-20": {
                            "id": "rt-20",
                            "topic_id": "20",
                            "title": "Example series",
                            "media_type": "series",
                            "magnet": "magnet:?xt=urn:btih:" + TORRENT_HASH,
                            "downloadable": True,
                        }
                    },
                }
            }
        )
        self.requests: list[dict[str, object]] = []
        self.events: list[str] = []
        self.responses: list[RpcResponse] = []
        self.instance_epoch: object = CREATED_EPOCH
        self.probe_status = 200
        self.probe_error = False
        self.session = types.SimpleNamespace(
            get=Mock(side_effect=self._get), post=Mock(side_effect=self._post)
        )
        self.m.async_get_clientsession = Mock(return_value=self.session)
        self.record_media_source = self.m._record_media_source
        self.m._record_media_source = AsyncMock(
            return_value={"ok": True, "queue_status": "setup_pending"}
        )
        self.call = types.SimpleNamespace(data={"result_id": "rt-20", "paused": False})

    def _get(self, url: str, **kwargs: object) -> RpcResponse:
        self.assertEqual(url, "http://127.0.0.1:8787/transmission/instance")
        self.events.append("instance")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertLessEqual(kwargs["timeout"]["total"], 3)
        self.assertEqual(kwargs["headers"]["X-HA-Host-Token"], "synthetic-media-token")
        if self.probe_error:
            raise TimeoutError
        return RpcResponse(
            {"ok": True, "daemon_epoch": self.instance_epoch},
            status=self.probe_status,
        )

    def _post(self, url: str, **kwargs: object) -> RpcResponse:
        self.events.append("source" if url.endswith("/kodi/media-source") else "add")
        self.requests.append({"url": url, **kwargs, "headers": dict(kwargs["headers"])})
        return self.responses.pop(0)

    def _replace_transport_state(self) -> None:
        self.hass.data[self.m.DOMAIN]["transmission_session_id"] = REPLACEMENT_SESSION
        self.instance_epoch = REPLACEMENT_EPOCH

    def _response(
        self, native_id: object = 7, *, duplicate: bool = False
    ) -> RpcResponse:
        key = "torrent_duplicate" if duplicate else "torrent_added"
        return RpcResponse(
            {"result": {key: {"id": native_id, "hash_string": TORRENT_HASH}}},
            on_text=self._replace_transport_state,
        )

    async def test_original_epoch_is_captured_before_add_and_retained(self) -> None:
        self.responses = [self._response()]
        result = await self.m._handle_add(self.hass, self.call)
        source = self.m._record_media_source.await_args.args[2]
        self.assertEqual(
            source["creation_instance"], {"id": 7, "daemon_epoch": CREATED_EPOCH}
        )
        self.assertEqual(self.events, ["instance", "add"])
        self.assertTrue(source["managed_queue"])
        self.assertTrue(source["start_after_setup"])
        self.assertTrue(self.requests[0]["json"]["params"]["paused"])
        self.assertNotIn("X-HA-Host-Token", self.requests[0]["headers"])
        self.assertFalse(self.requests[0]["allow_redirects"])
        self.assertTrue(result["ok"])
        self.assertNotIn(CREATED_SESSION, json.dumps(result))
        self.assertNotIn("session_sha256", source["creation_instance"])

    async def test_paused_new_series_still_pins_wanted_file_authorization(self) -> None:
        self.call.data["paused"] = True
        self.responses = [self._response(0)]
        await self.m._handle_add(self.hass, self.call)
        source = self.m._record_media_source.await_args.args[2]
        self.assertEqual(source["creation_instance"]["id"], 0)
        self.assertTrue(source["managed_queue"])
        self.assertFalse(source["start_after_setup"])

    async def test_duplicate_provenance_never_rearms_queue(self) -> None:
        self.responses = [self._response(8, duplicate=True)]
        result = await self.m._handle_add(self.hass, self.call)
        source = self.m._record_media_source.await_args.args[2]
        for key in ("creation_instance", "managed_queue", "start_after_setup"):
            self.assertNotIn(key, source)
        self.assertTrue(result["ok"])
        self.assertNotIn("warning", result)

    async def test_missing_or_malformed_creation_evidence_is_provenance_only(
        self,
    ) -> None:
        for epoch, native_id in (
            ("", 7),
            ("not-an-epoch", 7),
            (True, 7),
            (CREATED_EPOCH, None),
            (CREATED_EPOCH, True),
            (CREATED_EPOCH, -1),
        ):
            with self.subTest(native_id=native_id, epoch=epoch):
                self.instance_epoch = epoch
                self.responses = [self._response(native_id)]
                result = await self.m._handle_add(self.hass, self.call)
                source = self.m._record_media_source.await_args.args[2]
                for key in ("creation_instance", "managed_queue", "start_after_setup"):
                    self.assertNotIn(key, source)
                self.assertEqual(source["hash"], TORRENT_HASH)
                self.assertTrue(result["ok"])
                self.assertFalse(result["media_source"]["ok"])
                self.assertEqual(
                    result["media_source"]["error"], "creation_instance_unavailable"
                )
                self.assertIn("пауз", result["warning"])

    async def test_csrf_negotiation_and_rotation_do_not_change_creation_epoch(
        self,
    ) -> None:
        self.hass.data[self.m.DOMAIN]["transmission_session_id"] = ""
        self.responses = [
            RpcResponse({}, status=409, session=CREATED_SESSION),
            self._response(),
        ]
        await self.m._handle_add(self.hass, self.call)
        source = self.m._record_media_source.await_args.args[2]
        self.assertEqual(
            source["creation_instance"], {"id": 7, "daemon_epoch": CREATED_EPOCH}
        )
        self.assertEqual(self.events, ["instance", "add", "add"])
        self.assertEqual(
            self.requests[1]["headers"]["X-Transmission-Session-Id"], CREATED_SESSION
        )
        self.assertEqual(
            self.hass.data[self.m.DOMAIN]["transmission_session_id"],
            REPLACEMENT_SESSION,
        )

    async def test_probe_failure_keeps_the_new_series_paused_without_authority(
        self,
    ) -> None:
        for failed_status, network_error in ((302, False), (503, False), (200, True)):
            with self.subTest(status=failed_status, network_error=network_error):
                self.probe_status = failed_status
                self.probe_error = network_error
                self.instance_epoch = CREATED_EPOCH
                self.responses = [self._response()]
                result = await self.m._handle_add(self.hass, self.call)
                source = self.m._record_media_source.await_args.args[2]
                self.assertTrue(result["ok"])
                self.assertFalse(result["media_source"]["ok"])
                self.assertNotIn("managed_queue", source)
                self.assertTrue(self.requests[-1]["json"]["params"]["paused"])

    async def test_rpc_redirect_cannot_change_the_created_daemon(self) -> None:
        self.responses = [
            RpcResponse(
                {"result": {"torrent_added": {"id": 7, "hash_string": TORRENT_HASH}}},
                status=302,
            )
        ]
        with self.assertRaisesRegex(RuntimeError, "HTTP 302"):
            await self.m._handle_add(self.hass, self.call)
        self.assertFalse(self.requests[0]["allow_redirects"])
        self.m._record_media_source.assert_not_awaited()

    async def test_movie_provenance_does_not_require_creation_authority(self) -> None:
        self.hass.data[self.m.DOMAIN]["cache"]["rt-20"]["media_type"] = "movies"
        self.responses = [self._response()]
        result = await self.m._handle_add(self.hass, self.call)
        source = self.m._record_media_source.await_args.args[2]
        self.assertNotIn("creation_instance", source)
        self.assertNotIn("managed_queue", source)
        self.session.get.assert_not_called()
        self.assertTrue(result["ok"])

    async def test_media_routing_and_token_are_separate_from_browser_login(
        self,
    ) -> None:
        self.responses = [RpcResponse({"ok": True})]
        result = await self.record_media_source(
            self.hass, self.session, {"hash": TORRENT_HASH}
        )
        self.assertTrue(result["ok"])
        request = self.requests[0]
        self.assertEqual(request["url"], "http://127.0.0.1:8787/kodi/media-source")
        self.assertEqual(request["headers"]["X-HA-Host-Token"], "synthetic-media-token")
        self.assertFalse(request["allow_redirects"])

    async def test_no_login_fallback_when_media_configuration_is_missing(self) -> None:
        del self.cfg["media_bridge_url"]
        del self.cfg["media_bridge_token"]
        context = await self.m._prepare_creation_context(self.hass, self.session)
        result = await self.record_media_source(
            self.hass, self.session, {"hash": TORRENT_HASH}
        )
        self.assertEqual(context, {})
        self.assertEqual(result["error"], "media_bridge_not_configured")
        self.session.get.assert_not_called()
        self.session.post.assert_not_called()

    async def test_wrong_daemon_binding_is_rejected_before_any_bridge_request(
        self,
    ) -> None:
        for changed in (
            {"media_bridge_url": "http://different.example:8787"},
            {self.m.CONF_PORT: 9092},
            {self.m.CONF_PATH: "/another/rpc"},
        ):
            with self.subTest(changed=changed):
                old = dict(self.cfg)
                self.cfg.update(changed)
                context = await self.m._prepare_creation_context(
                    self.hass, self.session
                )
                result = await self.record_media_source(
                    self.hass, self.session, {"hash": TORRENT_HASH}
                )
                self.assertEqual(context, {})
                self.assertEqual(result["error"], "media_bridge_daemon_mismatch")
                self.session.get.assert_not_called()
                self.session.post.assert_not_called()
                self.cfg.clear()
                self.cfg.update(old)

    async def test_sd_dvd_animation_stays_series_through_add(self) -> None:
        for native_id, forum_id in enumerate((815, 816), start=7):
            with self.subTest(forum_id=forum_id):
                item = self.m.Candidate(
                    "20", "Animated Example DVDRip", forum_id=forum_id
                )
                self.assertTrue(self.m._looks_like_requested_media(item, "series"))
                self.assertFalse(self.m._looks_like_requested_media(item, "movies"))
                self.assertIn(forum_id, self.m._forum_ids(None, "series"))
                self.hass.data[self.m.DOMAIN]["cache"]["rt-20"]["media_type"] = (
                    self.m._candidate_media_type(item)
                )
                self.instance_epoch = CREATED_EPOCH
                before_awaits = self.m._record_media_source.await_count
                self.responses = [self._response(native_id)]
                await self.m._handle_add(self.hass, self.call)
                self.assertEqual(
                    self.m._record_media_source.await_count, before_awaits + 1
                )
                self.assertTrue(self.requests[-1]["json"]["params"]["paused"])
                source = self.m._record_media_source.await_args.args[2]
                self.assertTrue(source["managed_queue"])
                self.assertEqual(source["hash"], TORRENT_HASH)
                self.assertEqual(
                    source["creation_instance"],
                    {"id": native_id, "daemon_epoch": CREATED_EPOCH},
                )

    def test_animated_category_without_known_forum_is_positive_video(self) -> None:
        for category in ("Мультсериалы (SD Video)", "Мультсериалы (DVD Video)"):
            with self.subTest(category=category):
                item = self.m.Candidate(
                    "20", "Animated Example", forum_id=999999, forum_name=category
                )
                self.assertTrue(self.m._looks_like_video(item))
                self.assertTrue(self.m._looks_like_requested_media(item, "series"))
                self.assertFalse(self.m._looks_like_requested_media(item, "movies"))
        movie = self.m.Candidate(
            "21", "Animated Feature", forum_id=7, forum_name="Мультфильмы"
        )
        self.assertFalse(self.m._looks_like_series(movie))
