"""Keep recovery authority on the original torrent creation instance."""

# Standalone unittest fixtures use importlib mode without a package marker.
# Retain the existing harness and real unittest assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import asyncio
import copy
import runpy
import types
import unittest
from pathlib import Path

creation = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_creation_intent.py")))
)


class HeldSourceResponse(creation.RpcResponse):
    """Hold a real consumer's source response at the external HTTP boundary."""

    def __init__(self) -> None:
        super().__init__({"ok": False, "error": "source_registration_busy"}, status=409)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def json(self) -> dict[str, object]:
        self.entered.set()
        await self.release.wait()
        return self.payload


class RecoveryInstanceTests(unittest.IsolatedAsyncioTestCase):
    """Drive actual add and retry handlers with controlled native HTTP replies."""

    def setUp(self) -> None:
        self.boundary = creation.CreationIntentTests(methodName="runTest")
        self.boundary.setUp()
        self.m = self.boundary.m
        self.m._record_media_source = self.boundary.record_media_source
        self.hass = self.boundary.hass
        self.call = self.boundary.call

    async def add_instance(
        self,
        native_id: int,
        epoch: str,
        *,
        source_status: int = 409,
        paused: bool = False,
        duplicate: bool = False,
    ) -> dict[str, object]:
        self.boundary.instance_epoch = epoch
        self.call.data["paused"] = paused
        response_key = "torrent_duplicate" if duplicate else "torrent_added"
        payload = (
            {"ok": True, "queue_status": "setup_pending"}
            if source_status == 200
            else {"ok": False, "error": "source_registration_busy"}
        )
        self.boundary.responses = [
            creation.RpcResponse(
                {
                    "result": {
                        response_key: {
                            "id": native_id,
                            "hash_string": creation.TORRENT_HASH,
                        }
                    }
                }
            ),
            creation.RpcResponse(payload, status=source_status),
        ]
        return await self.m._handle_add(self.hass, self.call)

    def source_requests(self) -> list[dict[str, object]]:
        return [
            row["json"]
            for row in self.boundary.requests
            if row["url"].endswith("/kodi/media-source")
        ]

    async def assert_old_retry_has_no_native_effects(
        self, receipt: dict[str, object]
    ) -> dict[str, object]:
        posts = self.boundary.session.post.call_count
        gets = self.boundary.session.get.call_count
        response = await self.m._handle_source_retry(
            self.hass, types.SimpleNamespace(data={"receipt": receipt})
        )
        self.assertFalse(response["ok"])
        self.assertEqual(response["error_code"], "source_registration_superseded")
        self.assertFalse(response["source_recovery_retryable"])
        self.assertEqual(response["source_recovery"], receipt)
        self.assertEqual(self.boundary.session.post.call_count, posts)
        self.assertEqual(self.boundary.session.get.call_count, gets)
        return response

    async def test_new_id_registers_after_busy_deleted_instance(self) -> None:
        first = await self.add_instance(7, creation.CREATED_EPOCH)
        original = copy.deepcopy(first["source_recovery"])
        # Native torrent_added proves a new add, after the owner's removal of ID7.
        second = await self.add_instance(
            9, creation.CREATED_EPOCH, source_status=200, paused=True
        )
        self.assertTrue(second["ok"])
        self.assertTrue(second["media_source"]["ok"])
        self.assertNotIn("source_recovery", second)
        self.assertEqual(len(self.source_requests()), 2)
        self.assertEqual(
            self.source_requests()[-1]["creation_instance"],
            {"id": 9, "daemon_epoch": creation.CREATED_EPOCH},
        )
        self.assertFalse(self.source_requests()[-1]["start_after_setup"])
        await self.assert_old_retry_has_no_native_effects(original)
        self.assertEqual(first["source_recovery"], original)

    async def test_new_epoch_reuses_id_without_inheriting_uncertain_attempt(
        self,
    ) -> None:
        first = await self.add_instance(7, creation.CREATED_EPOCH, source_status=503)
        original = copy.deepcopy(first["source_recovery"])
        self.assertFalse(first["source_recovery_retryable"])
        second = await self.add_instance(7, creation.REPLACEMENT_EPOCH)
        self.assertTrue(second["ok"])
        self.assertEqual(second["media_source"]["error"], "source_registration_busy")
        self.assertTrue(second["source_recovery_retryable"])
        self.assertEqual(
            second["source_recovery"]["source"]["creation_instance"],
            {"id": 7, "daemon_epoch": creation.REPLACEMENT_EPOCH},
        )
        self.assertEqual(len(self.source_requests()), 2)
        await self.assert_old_retry_has_no_native_effects(original)

    async def test_duplicate_never_advances_the_retained_creation_instance(
        self,
    ) -> None:
        first = await self.add_instance(7, creation.CREATED_EPOCH)
        duplicate = await self.add_instance(
            9, creation.REPLACEMENT_EPOCH, source_status=200, duplicate=True
        )
        self.assertTrue(duplicate["ok"])
        self.assertEqual(duplicate["source_recovery"], first["source_recovery"])
        self.assertTrue(duplicate["source_recovery_retryable"])
        self.assertTrue(duplicate["warning"])
        provenance = self.source_requests()[-1]
        for field in ("creation_instance", "managed_queue", "start_after_setup"):
            self.assertNotIn(field, provenance)

    async def test_late_old_retry_updates_only_its_original_record(self) -> None:
        first = await self.add_instance(7, creation.CREATED_EPOCH)
        old_receipt = copy.deepcopy(first["source_recovery"])
        held = HeldSourceResponse()
        self.boundary.responses = [held]
        old_retry = asyncio.create_task(
            self.m._handle_source_retry(
                self.hass, types.SimpleNamespace(data={"receipt": old_receipt})
            )
        )
        try:
            await asyncio.wait_for(held.entered.wait(), 1)
            second = await self.add_instance(9, creation.REPLACEMENT_EPOCH, paused=True)
            new_receipt = copy.deepcopy(second["source_recovery"])
            self.assertEqual(new_receipt["source"]["creation_instance"]["id"], 9)
            held.release.set()
            old_result = await asyncio.wait_for(old_retry, 1)
            self.assertEqual(old_result["source_recovery"], old_receipt)
            self.assertFalse(old_result["source_recovery_retryable"])
            await self.assert_old_retry_has_no_native_effects(old_receipt)
            duplicate = await self.add_instance(
                9, creation.REPLACEMENT_EPOCH, source_status=200, duplicate=True
            )
            self.assertEqual(duplicate["source_recovery"], new_receipt)
            self.assertTrue(duplicate["source_recovery_retryable"])
            self.boundary.responses = [
                creation.RpcResponse({"ok": True, "queue_status": "setup_pending"})
            ]
            recovered = await self.m._handle_source_retry(
                self.hass, types.SimpleNamespace(data={"receipt": new_receipt})
            )
            self.assertTrue(recovered["ok"])
            self.assertEqual(self.source_requests()[-1], new_receipt["source"])
            self.assertFalse(self.source_requests()[-1]["start_after_setup"])
            self.assertEqual(self.boundary.events.count("add"), 3)
        finally:
            held.release.set()
            if not old_retry.done():
                old_retry.cancel()
            await asyncio.gather(old_retry, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
