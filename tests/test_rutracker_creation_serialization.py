"""Serialize native acceptance before retaining same-hash authority."""

# Standalone discovery and concrete unittest assertions are intentional.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import asyncio
import base64
import copy
import runpy
import types
import unittest
from pathlib import Path
from typing import Self
from unittest.mock import AsyncMock

instances = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_add_order.py")))
)
creation = instances.creation


class NativeAcceptance(creation.RpcResponse):
    """Delay acceptance itself, rather than an already accepted reply."""

    def __init__(
        self, state: dict[str, object], native_id: int, digest: str, *, held: bool
    ) -> None:
        super().__init__(
            {"result": {"torrent_added": {"id": native_id, "hash_string": digest}}}
        )
        self.state, self.native_id, self.digest = state, native_id, digest
        self.held = held
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.accepted = asyncio.Event()

    async def __aenter__(self) -> Self:
        """Record only creations accepted by the simulated daemon."""
        self.entered.set()
        if self.held:
            await self.release.wait()
        self.state[self.digest] = self.native_id
        self.accepted.set()
        return self


class CreationSerializationTests(instances.RecoveryAddOrderTests):
    """Keep receipt controls and exercise the real HTTP/RPC add handlers."""

    def second_call(self, magnet: str) -> types.SimpleNamespace:
        """Capture a separate request and its own selected row."""
        runtime = self.hass.data[self.m.DOMAIN]
        runtime["cache"]["rt-21"] = {
            **runtime["cache"]["rt-20"],
            "id": "rt-21",
            "magnet": magnet,
        }
        return types.SimpleNamespace(data={"result_id": "rt-21", "paused": True})

    async def native_reordering(self, second_hash: str) -> None:
        """Keep usable explicit recovery for the surviving native instance."""
        state: dict[str, object] = {}
        first_reply = NativeAcceptance(state, 7, creation.TORRENT_HASH, held=True)
        second_reply = NativeAcceptance(state, 9, creation.TORRENT_HASH, held=False)
        self.boundary.responses = [first_reply, second_reply]
        self.m._record_media_source = AsyncMock(
            return_value={
                "ok": False,
                "error": "source_registration_busy",
                "retryable": True,
            }
        )
        first = asyncio.create_task(self.m._handle_add(self.hass, self.call))
        second = None
        try:
            await asyncio.wait_for(first_reply.entered.wait(), 1)
            second = asyncio.create_task(
                self.m._handle_add(
                    self.hass, self.second_call("magnet:?xt=urn:btih:" + second_hash)
                )
            )
            for _ in range(8):
                await asyncio.sleep(0)
            if second_reply.accepted.is_set():
                await asyncio.wait_for(asyncio.shield(second), 1)
                # The owner removes B before the stalled daemon accepts A.
                state.pop(creation.TORRENT_HASH)
            first_reply.release.set()
            results = await asyncio.wait_for(asyncio.gather(first, second), 1)
            surviving_id = state[creation.TORRENT_HASH]
            receipt = next(
                copy.deepcopy(row["source_recovery"])
                for row in results
                if row["source_recovery"]["source"]["creation_instance"]["id"]
                == surviving_id
            )
            retried = await self.m._handle_source_retry(
                self.hass, types.SimpleNamespace(data={"receipt": receipt})
            )
            self.assertEqual(retried["error_code"], "source_registration_busy")
            self.assertTrue(retried["source_recovery_retryable"])
            self.assertEqual(
                self.m._record_media_source.await_args.args[2]["creation_instance"],
                {"id": surviving_id, "daemon_epoch": creation.CREATED_EPOCH},
            )
            self.assertEqual(self.boundary.events.count("add"), 2)
        finally:
            first_reply.release.set()
            tasks = [task for task in (first, second) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_native_acceptance_order_controls_current_recovery(self) -> None:
        """An earlier request accepted later cannot strand its surviving torrent."""
        await self.native_reordering(creation.TORRENT_HASH.upper())

    async def test_base32_alias_uses_the_same_creation_lock(self) -> None:
        """Equivalent infohash encodings cannot bypass same-torrent serialization."""
        digest = base64.b32encode(bytes.fromhex(creation.TORRENT_HASH)).decode()
        await self.native_reordering(digest)

    async def test_encoded_infohash_uses_the_same_creation_lock(self) -> None:
        """Percent encoding cannot disguise the same Transmission infohash."""
        await self.native_reordering("%61" * 40)

    async def parallel_control(self, *, cancel_first: bool) -> None:
        """Different hashes progress; cancellation releases the same-hash lock."""
        state: dict[str, object] = {}
        digest = creation.TORRENT_HASH if cancel_first else "b" * 40
        first_reply = NativeAcceptance(state, 7, creation.TORRENT_HASH, held=True)
        second_reply = NativeAcceptance(state, 9, digest, held=False)
        self.boundary.responses = [first_reply, second_reply]
        self.m._record_media_source = AsyncMock(
            return_value={
                "ok": False,
                "error": "source_registration_busy",
                "retryable": True,
            }
        )
        first = asyncio.create_task(self.m._handle_add(self.hass, self.call))
        second = None
        try:
            await asyncio.wait_for(first_reply.entered.wait(), 1)
            self.boundary.instance_epoch = creation.REPLACEMENT_EPOCH
            second = asyncio.create_task(
                self.m._handle_add(
                    self.hass, self.second_call("magnet:?xt=urn:btih:" + digest)
                )
            )
            if cancel_first:
                for _ in range(8):
                    await asyncio.sleep(0)
                self.assertFalse(second_reply.entered.is_set())
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
            result = await asyncio.wait_for(second, 1)
            self.assertTrue(second_reply.accepted.is_set())
            self.assertFalse(first_reply.accepted.is_set())
            self.assertTrue(result["source_recovery_retryable"])
            self.assertEqual(
                result["source_recovery"]["source"]["creation_instance"],
                {"id": 9, "daemon_epoch": creation.REPLACEMENT_EPOCH},
            )
        finally:
            first_reply.release.set()
            tasks = [task for task in (first, second) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_unrelated_hash_does_not_wait_for_stalled_creation(self) -> None:
        """The guard does not serialize independent torrent additions."""
        await self.parallel_control(cancel_first=False)

    async def test_cancelled_creation_releases_lock_before_fresh_epoch(self) -> None:
        """A cancelled transport cannot deadlock later original-instance proof."""
        await self.parallel_control(cancel_first=True)


if __name__ == "__main__":
    unittest.main()
