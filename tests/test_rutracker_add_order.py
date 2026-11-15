"""Preserve source recovery when genuine add replies complete out of order."""

# Preserve nonpackage discovery and the existing concrete unittest assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import asyncio
import copy
import json
import runpy
import types
import unittest
from pathlib import Path

instances = types.SimpleNamespace(
    **runpy.run_path(
        str(Path(__file__).with_name("test_rutracker_recovery_instances.py"))
    )
)
creation = instances.creation


class HeldAddResponse(creation.RpcResponse):
    """Delay only the original native add reply, after its request was sent."""

    def __init__(self) -> None:
        super().__init__(
            {
                "result": {
                    "torrent_added": {"id": 7, "hash_string": creation.TORRENT_HASH}
                }
            }
        )
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def text(self) -> str:
        """Keep the native completion ordered independently of later handoffs."""
        self.entered.set()
        await self.release.wait()
        return json.dumps(self.payload)


class RecoveryAddOrderTests(instances.RecoveryInstanceTests):
    """Add ordering controls retain the four existing instance/retry contracts."""

    async def delayed_add_cannot_supersede(self, native_id: int, epoch: str) -> None:
        """Serialize native replies, then allow independent source responses."""
        held = HeldAddResponse()
        source_held = instances.HeldSourceResponse()
        self.boundary.responses = [held]
        first = asyncio.create_task(self.m._handle_add(self.hass, self.call))
        second_task = None
        try:
            await asyncio.wait_for(held.entered.wait(), 1)
            self.boundary.instance_epoch = epoch
            self.call.data["paused"] = True
            self.boundary.responses = [
                source_held,
                creation.RpcResponse(
                    {
                        "result": {
                            "torrent_added": {
                                "id": native_id,
                                "hash_string": creation.TORRENT_HASH,
                            }
                        }
                    }
                ),
                creation.RpcResponse(
                    {"ok": False, "error": "source_registration_busy"}, status=409
                ),
            ]
            second_task = asyncio.create_task(self.m._handle_add(self.hass, self.call))
            for _ in range(8):
                await asyncio.sleep(0)
            self.assertEqual(self.boundary.events.count("add"), 1)
            held.release.set()
            await asyncio.wait_for(source_held.entered.wait(), 1)
            second = await asyncio.wait_for(second_task, 1)
            new_receipt = copy.deepcopy(second["source_recovery"])
            self.assertTrue(second["source_recovery_retryable"])
            source_held.release.set()
            old_result = await asyncio.wait_for(first, 1)
            old_receipt = copy.deepcopy(old_result["source_recovery"])
            self.boundary.responses = [
                creation.RpcResponse({"ok": True, "queue_status": "setup_pending"})
            ]
            recovered = await self.m._handle_source_retry(
                self.hass, types.SimpleNamespace(data={"receipt": new_receipt})
            )
            self.assertTrue(recovered["ok"], recovered)
            self.assertEqual(self.source_requests()[-1], new_receipt["source"])
            self.assertFalse(self.source_requests()[-1]["start_after_setup"])
            self.assertEqual(
                new_receipt["source"]["creation_instance"],
                {"id": native_id, "daemon_epoch": epoch},
            )
            self.assertEqual(
                old_receipt["source"]["creation_instance"],
                {"id": 7, "daemon_epoch": creation.CREATED_EPOCH},
            )
            self.assertEqual(
                old_result["media_source"]["error"], "source_registration_superseded"
            )
            self.assertFalse(old_result["source_recovery_retryable"])
            # Both original POSTs plus explicit retry remain observable.
            self.assertEqual(len(self.source_requests()), 3)
            await self.assert_old_retry_has_no_native_effects(old_receipt)
            self.assertEqual(self.boundary.events.count("add"), 2)
        finally:
            held.release.set()
            source_held.release.set()
            tasks = [task for task in (first, second_task) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_delayed_old_id_reply_cannot_displace_newer_genuine_add(self) -> None:
        """Retain ID9 recovery when the earlier ID7 response arrives last."""
        await self.delayed_add_cannot_supersede(9, creation.CREATED_EPOCH)

    async def test_delayed_old_epoch_cannot_displace_same_id_on_new_daemon(
        self,
    ) -> None:
        """Order requests independently of reusable IDs and nonordered epochs."""
        await self.delayed_add_cannot_supersede(7, creation.REPLACEMENT_EPOCH)

    async def test_later_duplicate_does_not_supersede_an_awaiting_genuine_add(
        self,
    ) -> None:
        """A queued duplicate cannot cancel the retained original queue intent."""
        held = HeldAddResponse()
        self.boundary.responses = [held]
        first = asyncio.create_task(self.m._handle_add(self.hass, self.call))
        second_task = None
        try:
            await asyncio.wait_for(held.entered.wait(), 1)
            self.boundary.responses = [
                creation.RpcResponse(
                    {"ok": False, "error": "source_registration_busy"}, status=409
                ),
                creation.RpcResponse(
                    {
                        "result": {
                            "torrent_duplicate": {
                                "id": 7,
                                "hash_string": creation.TORRENT_HASH,
                            }
                        }
                    }
                ),
                creation.RpcResponse({"ok": True}),
            ]
            second_task = asyncio.create_task(self.m._handle_add(self.hass, self.call))
            for _ in range(8):
                await asyncio.sleep(0)
            self.assertEqual(self.boundary.events.count("add"), 1)
            held.release.set()
            created, duplicate = await asyncio.wait_for(
                asyncio.gather(first, second_task), 1
            )
            self.assertTrue(duplicate["ok"])
            for field in ("creation_instance", "managed_queue", "start_after_setup"):
                self.assertNotIn(field, self.source_requests()[-1])
            self.assertTrue(created["source_recovery_retryable"])
            self.assertEqual(
                created["source_recovery"]["source"]["creation_instance"],
                {"id": 7, "daemon_epoch": creation.CREATED_EPOCH},
            )
            self.assertTrue(created["source_recovery"]["source"]["start_after_setup"])
            self.assertEqual(len(self.source_requests()), 2)
            self.assertEqual(self.boundary.events.count("add"), 2)
        finally:
            held.release.set()
            tasks = [task for task in (first, second_task) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
