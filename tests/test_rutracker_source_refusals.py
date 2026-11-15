"""Retry only bridge refusals proven to precede source registration."""

# Keep standalone importlib/unittest discovery and real assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import copy
import importlib.util
import runpy
import types
import unittest
from contextlib import nullcontext
from pathlib import Path
from typing import Self
from unittest.mock import ANY, Mock, patch

creation = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_creation_intent.py")))
)


class LostSourceResponse(creation.RpcResponse):
    """Lose the response after the source POST was dispatched."""

    async def __aenter__(self) -> Self:
        """Raise after dispatch without acknowledging whether a write occurred."""
        raise TimeoutError


class SourceRefusalTests(unittest.IsolatedAsyncioTestCase):
    """Exercise actual add and retry handlers with offline HTTP replies."""

    def setUp(self) -> None:
        self.boundary = creation.CreationIntentTests(methodName="runTest")
        self.boundary.setUp()
        self.m = self.boundary.m
        self.m._record_media_source = self.boundary.record_media_source
        self.hass = self.boundary.hass
        self.call = self.boundary.call

    async def add_with_source_response(
        self, payload: dict[str, object], status: int, *, lost: bool = False
    ) -> dict[str, object]:
        response_type = LostSourceResponse if lost else creation.RpcResponse
        self.boundary.responses = [
            self.boundary._response(),
            response_type(payload, status=status),
        ]
        return await self.m._handle_add(self.hass, self.call)

    async def assert_refusal_can_be_retried(self, error: str, *, paused: bool) -> None:
        self.call.data["paused"] = paused
        response = await self.add_with_source_response(
            {"ok": False, "error": error}, 409
        )
        self.assertTrue(response["ok"])
        self.assertEqual(response["media_source"]["error"], error)
        self.assertTrue(response["source_recovery_retryable"])
        receipt = copy.deepcopy(response["source_recovery"])
        self.assertEqual(
            receipt["source"]["creation_instance"],
            {"id": 7, "daemon_epoch": creation.CREATED_EPOCH},
        )
        self.assertEqual(receipt["source"]["start_after_setup"], not paused)
        self.assertEqual(self.boundary.events.count("add"), 1)
        self.assertEqual(self.boundary.events.count("source"), 1)
        self.assertTrue(self.boundary.requests[0]["json"]["params"]["paused"])
        self.boundary.responses = [
            creation.RpcResponse({"ok": True, "queue_status": "setup_pending"})
        ]
        gets = self.boundary.session.get.call_count
        retried = await self.m._handle_source_retry(
            self.hass, types.SimpleNamespace(data={"receipt": receipt})
        )
        self.assertTrue(retried["ok"])
        self.assertEqual(self.boundary.requests[-1]["json"], receipt["source"])
        self.assertEqual(self.boundary.events.count("add"), 1)
        self.assertEqual(self.boundary.events.count("source"), 2)
        self.assertEqual(self.boundary.session.get.call_count, gets)

    async def assert_uncertain_cannot_retry(self, response: dict[str, object]) -> None:
        self.assertTrue(response["ok"])
        self.assertFalse(response["source_recovery_retryable"])
        receipt = response["source_recovery"]
        posts = self.boundary.session.post.call_count
        gets = self.boundary.session.get.call_count
        retried = await self.m._handle_source_retry(
            self.hass, types.SimpleNamespace(data={"receipt": receipt})
        )
        self.assertEqual(retried["error_code"], "source_registration_uncertain")
        self.assertEqual(self.boundary.session.post.call_count, posts)
        self.assertEqual(self.boundary.session.get.call_count, gets)

    async def test_disabled_catalogue_preserves_original_explicit_retry(self) -> None:
        await self.assert_refusal_can_be_retried("media_catalog_disabled", paused=False)

    async def test_held_writer_lease_preserves_paused_creation_retry(self) -> None:
        await self.assert_refusal_can_be_retried("catalog_in_use", paused=True)

    async def test_latched_startup_failure_preserves_original_explicit_retry(
        self,
    ) -> None:
        for error, paused in (
            ("history_unreadable", False),
            ("catalog_lease_file_invalid", True),
            ("catalog_lease_file_replaced", False),
            ("media_startup_failed", True),
        ):
            with self.subTest(error=error, paused=paused):
                self.setUp()
                await self.assert_refusal_can_be_retried(error, paused=paused)

    async def test_success_status_cannot_claim_no_write_retry_authority(self) -> None:
        for error in self.m.SOURCE_NO_WRITE_ERRORS:
            with self.subTest(error=error):
                self.setUp()
                response = await self.add_with_source_response(
                    {"ok": False, "error": error, "retryable": True}, 200
                )
                await self.assert_uncertain_cannot_retry(response)

    async def test_conflict_requires_explicit_negative_producer_ack(self) -> None:
        for payload in (
            {"ok": True, "error": "source_registration_busy"},
            {"error": "source_registration_busy"},
            {"ok": True, "error": "media_catalog_disabled"},
            {"error": "catalog_in_use"},
            {"ok": True, "error": "history_unreadable"},
            {"error": "media_startup_failed"},
        ):
            with self.subTest(payload=payload):
                self.setUp()
                response = await self.add_with_source_response(payload, 409)
                await self.assert_uncertain_cannot_retry(response)

    async def test_unknown_conflict_and_server_error_remain_uncertain(self) -> None:
        for status, error in (
            (409, "creation_instance_changed"),
            (500, "media_catalog_disabled"),
            (503, "catalog_in_use"),
            (503, "history_unreadable"),
            (500, "media_startup_failed"),
            (409, "metadata_cleanup_pending"),
        ):
            with self.subTest(status=status, error=error):
                self.setUp()
                response = await self.add_with_source_response(
                    {"ok": False, "error": error, "retryable": True}, status
                )
                await self.assert_uncertain_cannot_retry(response)

    async def test_lost_source_response_is_never_replayed(self) -> None:
        response = await self.add_with_source_response({}, 200, lost=True)
        self.assertEqual(self.boundary.events.count("source"), 1)
        await self.assert_uncertain_cannot_retry(response)

    async def test_explicit_retry_loses_permission_after_an_unknown_conflict(
        self,
    ) -> None:
        response = await self.add_with_source_response(
            {"ok": False, "error": "media_catalog_disabled"}, 409
        )
        self.assertTrue(response["source_recovery_retryable"])
        receipt = response["source_recovery"]
        self.boundary.responses = [
            creation.RpcResponse(
                {"ok": False, "error": "creation_instance_changed"}, status=409
            )
        ]
        retried = await self.m._handle_source_retry(
            self.hass, types.SimpleNamespace(data={"receipt": receipt})
        )
        self.assertFalse(retried["ok"])
        self.assertFalse(retried["source_recovery_retryable"])
        posts = self.boundary.session.post.call_count
        second = await self.m._handle_source_retry(
            self.hass, types.SimpleNamespace(data={"receipt": receipt})
        )
        self.assertEqual(second["error_code"], "source_registration_uncertain")
        self.assertEqual(self.boundary.session.post.call_count, posts)


class SourceStartupRefusalTests(unittest.TestCase):
    """Bind the retryable codes to the actual producer's pre-registration route."""

    @classmethod
    def setUpClass(cls) -> None:
        path = Path(__file__).resolve().parents[1] / "scripts/host/ha-host-actions.py"
        spec = importlib.util.spec_from_file_location("source_startup_refusal", path)
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def test_latched_errors_return_conflict_before_source_registration(self) -> None:
        for error in (
            "catalog_in_use",
            "history_unreadable",
            "catalog_lease_file_invalid",
            "catalog_lease_file_replaced",
            "media_startup_failed",
        ):
            with self.subTest(error=error):
                controller = types.SimpleNamespace(register_source=Mock())
                handler = object.__new__(self.host.Handler)
                handler.command = "POST"
                handler.path = "/kodi/media-source"
                handler.authorized = Mock(return_value=True)
                handler.read_json_body = Mock(return_value={"hash": "a" * 40})
                handler.send_json = Mock()
                had_audit = hasattr(self.host, "_audit")
                audit_context = (
                    patch.object(self.host, "_audit") if had_audit else nullcontext()
                )
                with (
                    patch.object(self.host, "KODI_MEDIA_ENABLED", new=True),
                    patch.object(self.host, "_MEDIA", controller),
                    patch.dict(self.host._MEDIA_STARTUP, error=error),
                    audit_context as audit,
                ):
                    self.assertEqual(hasattr(self.host, "_audit"), had_audit)
                    handler.handle_route()
                handler.send_json.assert_called_once_with(
                    409, {"ok": False, "error": error}
                )
                controller.register_source.assert_not_called()
                if audit is not None:
                    audit.assert_called_once_with(
                        "request",
                        route="/kodi/media-source",
                        method="POST",
                        status=409,
                        error_class="MediaError",
                        elapsed_ms=ANY,
                    )


if __name__ == "__main__":
    unittest.main()
