"""Recover a confirmed busy source handoff without repeating torrent creation."""

# Preserve the existing nonpackage unittest harness and its real assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import asyncio
import copy
import json
import runpy
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

creation = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_creation_intent.py")))
)


class SourceRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the complete consumer with only offline HTTP boundaries."""

    def setUp(self) -> None:
        self.boundary = creation.CreationIntentTests(methodName="runTest")
        self.boundary.setUp()
        self.m = self.boundary.m
        self.m._record_media_source = self.boundary.record_media_source
        self.hass = self.boundary.hass
        self.call = self.boundary.call

    async def busy_add(self, *, paused: bool = False) -> dict[str, object]:
        self.call.data["paused"] = paused
        self.boundary.responses = [
            self.boundary._response(),
            creation.RpcResponse(
                {"ok": False, "error": "source_registration_busy"}, status=409
            ),
        ]
        return await self.m._handle_add(self.hass, self.call)

    async def test_busy_receipt_survives_a_duplicate_without_rearming(self) -> None:
        first = await self.busy_add()
        self.boundary.responses = [
            self.boundary._response(8, duplicate=True),
            creation.RpcResponse({"ok": True, "queue_status": "unmanaged"}),
        ]
        duplicate = await self.m._handle_add(self.hass, self.call)
        sources = [
            row["json"]
            for row in self.boundary.requests
            if row["url"].endswith("/kodi/media-source")
        ]
        self.assertEqual(sources[0]["creation_instance"]["id"], 7)
        for field in ("creation_instance", "managed_queue", "start_after_setup"):
            self.assertNotIn(field, sources[1])
        self.assertTrue(first["ok"])
        self.assertTrue(duplicate["ok"])
        self.assertIn("source_recovery", first)
        self.assertEqual(first["source_recovery"], duplicate["source_recovery"])
        self.assertTrue(duplicate["warning"])
        receipt = first["source_recovery"]
        self.assertEqual(
            receipt["source"]["creation_instance"],
            {"id": 7, "daemon_epoch": creation.CREATED_EPOCH},
        )
        for secret in (
            creation.CREATED_SESSION,
            creation.REPLACEMENT_SESSION,
            "synthetic-media-token",
            "synthetic-login-token",
        ):
            self.assertNotIn(secret, json.dumps(receipt))

    async def test_explicit_retry_keeps_original_pause_and_never_adds_again(
        self,
    ) -> None:
        first = await self.busy_add(paused=True)
        receipt = first["source_recovery"]
        self.assertFalse(receipt["source"]["start_after_setup"])
        before_gets = self.boundary.session.get.call_count
        self.boundary.responses = [
            creation.RpcResponse({"ok": True, "queue_status": "setup_pending"})
        ]
        retry = types.SimpleNamespace(data={"receipt": receipt})
        response = await self.m._handle_source_retry(self.hass, retry)
        self.assertTrue(response["ok"])
        self.assertNotIn("source_recovery", response)
        self.assertEqual(self.boundary.session.get.call_count, before_gets)
        self.assertEqual(self.boundary.events.count("add"), 1)
        self.assertEqual(self.boundary.requests[-1]["json"], receipt["source"])
        posts = self.boundary.session.post.call_count
        repeated = await self.m._handle_source_retry(self.hass, retry)
        self.assertTrue(repeated["media_source"]["already_registered"])
        self.assertEqual(self.boundary.session.post.call_count, posts)

    async def test_changed_endpoints_cannot_receive_the_original_setup(self) -> None:
        receipt = (await self.busy_add())["source_recovery"]
        baseline = dict(self.boundary.cfg)
        for changes in (
            {
                self.m.CONF_HOST: "second.example",
                "media_bridge_url": "http://second.example:8787",
            },
            {self.m.CONF_PORT: 9092},
            {self.m.CONF_PATH: "/other/rpc"},
            {"media_bridge_url": "http://127.0.0.1:8799"},
            {"media_bridge_url": "http://private-user:private-password@127.0.0.1:8787"},
            {"media_bridge_url": "http://127.0.0.1:8787/?token=private-query"},
            {"media_bridge_url": "http://127.0.0.1:8787/#private-fragment"},
        ):
            with self.subTest(changed_fields=sorted(changes)):
                self.boundary.cfg.clear()
                self.boundary.cfg.update({**baseline, **changes})
                posts = self.boundary.session.post.call_count
                gets = self.boundary.session.get.call_count
                response = await self.m._handle_source_retry(
                    self.hass, types.SimpleNamespace(data={"receipt": receipt})
                )
                self.assertFalse(response["ok"])
                self.assertEqual(
                    response["error_code"], "source_registration_target_changed"
                )
                self.assertEqual(self.boundary.session.post.call_count, posts)
                self.assertEqual(self.boundary.session.get.call_count, gets)
                for secret in (
                    "private-user",
                    "private-password",
                    "private-query",
                    "private-fragment",
                ):
                    self.assertNotIn(secret, json.dumps(response))
        self.boundary.cfg.clear()
        self.boundary.cfg.update(baseline)

    async def test_changed_hash_or_creation_proof_is_not_adopted(self) -> None:
        receipt = (await self.busy_add())["source_recovery"]
        for field, value in (
            ("hash", "b" * 40),
            ("id", 8),
            ("daemon_epoch", creation.REPLACEMENT_EPOCH),
        ):
            with self.subTest(field=field):
                changed = copy.deepcopy(receipt)
                if field == "hash":
                    changed["source"][field] = value
                else:
                    changed["source"]["creation_instance"][field] = value
                posts = self.boundary.session.post.call_count
                response = await self.m._handle_source_retry(
                    self.hass, types.SimpleNamespace(data={"receipt": changed})
                )
                self.assertFalse(response["ok"])
                self.assertEqual(response["error_code"], "source_recovery_not_retained")
                self.assertEqual(self.boundary.session.post.call_count, posts)

    async def test_lost_runtime_receipt_fails_closed_without_reconstruction(
        self,
    ) -> None:
        receipt = (await self.busy_add())["source_recovery"]
        self.hass.data[self.m.DOMAIN]["source_registration_recoveries"].clear()
        posts = self.boundary.session.post.call_count
        response = await self.m._handle_source_retry(
            self.hass, types.SimpleNamespace(data={"receipt": receipt})
        )
        self.assertEqual(response["error_code"], "source_recovery_not_retained")
        self.assertEqual(self.boundary.session.post.call_count, posts)

    async def test_uncertain_retry_cannot_replay_the_original_start_intent(
        self,
    ) -> None:
        receipt = (await self.busy_add())["source_recovery"]
        self.boundary.session.post.side_effect = TimeoutError
        call = types.SimpleNamespace(data={"receipt": receipt})
        first = await self.m._handle_source_retry(self.hass, call)
        self.assertFalse(first["ok"])
        self.assertFalse(first["source_recovery_retryable"])
        posts = self.boundary.session.post.call_count
        second = await self.m._handle_source_retry(self.hass, call)
        self.assertEqual(second["error_code"], "source_registration_uncertain")
        self.assertEqual(self.boundary.session.post.call_count, posts)

    async def test_concurrent_explicit_retries_share_one_registration_attempt(
        self,
    ) -> None:
        receipt = (await self.busy_add())["source_recovery"]
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold(*_args: object) -> dict[str, object]:
            entered.set()
            await release.wait()
            return {"ok": True, "queue_status": "setup_pending"}

        self.m._record_media_source = AsyncMock(side_effect=hold)
        call = types.SimpleNamespace(data={"receipt": receipt})
        first = asyncio.create_task(self.m._handle_source_retry(self.hass, call))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            second = await self.m._handle_source_retry(self.hass, call)
            self.assertEqual(second["error_code"], "source_registration_inflight")
            self.m._record_media_source.assert_awaited_once()
            release.set()
            response = await asyncio.wait_for(first, 1)
            self.assertTrue(response["ok"])
        finally:
            release.set()
            if not first.done():
                first.cancel()
            await asyncio.gather(first, return_exceptions=True)

    async def test_a_new_confirmed_add_can_follow_completed_registration(self) -> None:
        self.boundary.responses = [
            self.boundary._response(),
            creation.RpcResponse({"ok": True, "queue_status": "setup_pending"}),
        ]
        first = await self.m._handle_add(self.hass, self.call)
        self.assertTrue(first["media_source"]["ok"])
        self.boundary.responses = [
            self.boundary._response(9),
            creation.RpcResponse({"ok": True, "queue_status": "setup_pending"}),
        ]
        second = await self.m._handle_add(self.hass, self.call)
        self.assertTrue(second["media_source"]["ok"])
        source = self.boundary.requests[-1]["json"]
        self.assertEqual(source["creation_instance"]["id"], 9)
        self.assertEqual(
            source["creation_instance"]["daemon_epoch"], creation.REPLACEMENT_EPOCH
        )
        self.assertEqual(self.boundary.events.count("add"), 2)

    async def test_retry_service_registers_the_actual_response_handler(self) -> None:
        self.hass.services = types.SimpleNamespace(async_register=Mock())
        self.m.async_setup_snapshot_services = Mock()
        await self.m.async_setup(self.hass, {self.m.DOMAIN: self.boundary.cfg})
        registration = next(
            call
            for call in self.hass.services.async_register.call_args_list
            if call.args[1] == "retry_source_registration"
        )
        self.assertEqual(registration.kwargs["supports_response"], "only")
        response = await registration.args[2](
            types.SimpleNamespace(data={"receipt": {}})
        )
        self.assertEqual(response["error_code"], "source_recovery_invalid")
        self.boundary.session.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
