"""Bind a source registration before committing a newer queue's authority."""

# Keep the established standalone unittest harness and explicit assertions.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import asyncio
import copy
import importlib.util
import runpy
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any, Self
from unittest.mock import Mock, patch

creation = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_creation_intent.py")))
)
ROOT = Path(__file__).resolve().parents[1]


class BridgeResponse(creation.RpcResponse):
    """Commit through the real route only when a held HTTP request reaches it."""

    def __init__(
        self, owner: SourceCommitTests, source: dict[str, Any], *, held: bool
    ) -> None:
        super().__init__({})
        self.owner = owner
        self.source = copy.deepcopy(source)
        self.held = held

    async def __aenter__(self) -> Self:
        """Complete controlled HTTP delivery before returning its response."""
        if self.held:
            self.owner.entered.set()
            await self.owner.release.wait()
        try:
            result = self.owner.bridge.kodi_media_source(self.source)
        except self.owner.media.MediaError as error:
            self.status = 409
            self.payload = {"ok": False, "error": str(error)}
        else:
            self.payload = {"ok": True, **result}
            self.owner.committed.append(copy.deepcopy(self.source))
        return self


class SourceCommitTests(unittest.IsolatedAsyncioTestCase):
    """Drive the actual HA producer and bridge catalogue at a delayed POST."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "source_commit_bridge", ROOT / "scripts/host/ha-host-actions.py"
        )
        cls.bridge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.bridge)

    def setUp(self) -> None:
        self.boundary = creation.CreationIntentTests(methodName="runTest")
        self.boundary.setUp()
        self.m = self.boundary.m
        self.m._record_media_source = self.boundary.record_media_source
        self.hass = self.boundary.hass
        self.media = self.bridge._media_module
        folder = tempfile.TemporaryDirectory(prefix="ha-source-commit-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.committed: list[dict[str, Any]] = []
        self.mutations: list[tuple[str, dict[str, Any]]] = []
        self.reads: list[str] = []
        self.snapshot_error: Exception | None = None
        self.native = {
            "hashString": creation.TORRENT_HASH,
            "id": 7,
            "_daemon_epoch": creation.CREATED_EPOCH,
            "_rpc_session": creation.CREATED_SESSION,
            "addedDate": 100,
            "name": "Example.Show.S01",
            "downloadDir": str(self.download),
            "status": 0,
            "files": [
                {
                    "name": f"Example.Show.S01E{number:02}.mkv",
                    "length": 1024,
                    "bytesCompleted": 0,
                }
                for number in range(1, 13)
            ],
            "fileStats": [{"wanted": True, "bytesCompleted": 0} for _ in range(12)],
        }

        state = self.root / "state"
        lease = self.bridge._catalog_lock_module.CatalogWriterLease(state)
        self.catalog = self.media.MediaCatalog(
            state, self.root / "library", self.root / "torrents", minimum_size=1
        )
        services = self.media.MediaServices(
            self.unexpected_rpc,
            self.unexpected_rpc,
            lambda: self.snapshots("observer"),
            lambda: False,
            lambda *_args, **_kwargs: None,
            self.mutate,
            playback_torrents=lambda: self.snapshots("bounded"),
        )
        self.controller = self.media.MediaController(
            self.catalog, services, writer_lease=lease
        )
        self.addCleanup(self.controller.close)
        for target, name, value in (
            (self.bridge, "KODI_MEDIA_ENABLED", True),
            (self.bridge, "_MEDIA", self.controller),
            (self.bridge, "_MEDIA_STARTUP", {"error": None}),
            (
                self.media._torrent_module.shutil,
                "disk_usage",
                lambda _path: types.SimpleNamespace(free=1024**4),
            ),
        ):
            replacement = patch.object(target, name, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.boundary.session.post = Mock(side_effect=self.post)

    @staticmethod
    def unexpected_rpc(*_args: Any, **_kwargs: Any) -> Any:
        message = "unexpected_unbound_or_kodi_rpc"
        raise AssertionError(message)

    def snapshots(self, channel: str) -> list[dict[str, Any]]:
        self.reads.append(channel)
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return [copy.deepcopy(self.native)]

    def mutate(
        self, method: str, arguments: dict[str, Any], current: dict[str, Any]
    ) -> dict[str, Any]:
        for field in ("id", "hashString", "_daemon_epoch", "addedDate"):
            self.assertEqual(current[field], self.native[field])
        self.mutations.append((method, copy.deepcopy(arguments)))
        if method == "torrent-set":
            for index in arguments.get("files-wanted", []):
                self.native["fileStats"][index]["wanted"] = True
            for index in arguments.get("files-unwanted", []):
                self.native["fileStats"][index]["wanted"] = False
        elif method in {"torrent-start", "torrent-stop"}:
            self.native["status"] = 4 if method == "torrent-start" else 0
        else:
            raise AssertionError(method)
        return {"result": "success", "arguments": {}}

    def post(self, url: str, **kwargs: Any) -> creation.RpcResponse:
        self.boundary.requests.append({"url": url, **kwargs})
        if url.endswith("/kodi/media-source"):
            proof = kwargs["json"].get("creation_instance")
            held = proof == {"id": 7, "daemon_epoch": creation.CREATED_EPOCH}
            return BridgeResponse(
                self, kwargs["json"], held=held and not self.release.is_set()
            )
        return creation.RpcResponse(
            {
                "result": {
                    "torrent_added": {
                        "id": self.native["id"],
                        "hash_string": creation.TORRENT_HASH,
                    }
                }
            }
        )

    async def add(self, *, paused: bool) -> dict[str, Any]:
        return await self.m._handle_add(
            self.hass,
            types.SimpleNamespace(data={"result_id": "rt-20", "paused": paused}),
        )

    async def reverse_commits(self, native_id: int, epoch: str) -> None:
        old = asyncio.create_task(self.add(paused=False))
        try:
            await asyncio.wait_for(self.entered.wait(), 1)
            self.native.update(id=native_id, _daemon_epoch=epoch, addedDate=200)
            self.boundary.instance_epoch = epoch
            replacement = await self.add(paused=True)
            proof = {"id": native_id, "daemon_epoch": epoch}
            record = next(
                value
                for value in self.m._source_recovery_records(self.hass).values()
                if value["receipt"]["source"]["creation_instance"] == proof
            )
            accepted = self.catalog.path.read_bytes()
            generation = self.catalog.state["sources"][creation.TORRENT_HASH][
                "queue_generation"
            ]
            self.release.set()
            superseded = await asyncio.wait_for(old, 1)
            after_old = self.catalog.path.read_bytes()
            posts = self.boundary.session.post.call_count
            retry = await self.m._handle_source_retry(
                self.hass,
                types.SimpleNamespace(
                    data={"receipt": copy.deepcopy(record["receipt"])}
                ),
            )
            self.assertTrue(replacement["media_source"]["ok"])
            self.assertEqual(record["state"], "complete")
            self.assertTrue(retry["media_source"]["already_registered"])
            self.assertEqual(self.boundary.session.post.call_count, posts)
            self.assertEqual(
                superseded["media_source"]["error"], "source_registration_superseded"
            )
            self.controller.refresh(scan=False)
            source = self.catalog.state["sources"][creation.TORRENT_HASH]
            with self.subTest(boundary="durable_commit"):
                self.assertEqual(after_old, accepted)
                self.assertEqual(source["creation_instance"], proof)
                self.assertEqual(source["queue_generation"], generation)
            with self.subTest(boundary="observer_management"):
                self.assertTrue(source["managed_queue"])
                self.assertFalse(source["start_after_setup"])
                self.assertEqual(
                    [row["wanted"] for row in self.native["fileStats"]],
                    [True] * 10 + [False] * 2,
                )
            self.assertEqual(self.native["status"], 0)
            self.assertNotIn("torrent-start", [name for name, _args in self.mutations])
        finally:
            self.release.set()
            if not old.done():
                old.cancel()
            await asyncio.gather(old, return_exceptions=True)

    async def test_new_id_survives_reverse_registration_commits(self) -> None:
        await self.reverse_commits(9, creation.CREATED_EPOCH)

    async def test_new_epoch_survives_reverse_registration_commits(self) -> None:
        await self.reverse_commits(7, creation.REPLACEMENT_EPOCH)

    async def test_snapshot_failure_is_retryable_before_any_catalogue_write(
        self,
    ) -> None:
        self.release.set()
        self.bridge.kodi_media_source({"hash": creation.TORRENT_HASH})
        previous = self.catalog.path.read_bytes()
        self.snapshot_error = OSError("synthetic_native_unavailable")
        result = await self.add(paused=True)
        self.assertEqual(self.catalog.path.read_bytes(), previous)
        self.assertEqual(
            result["media_source"]["error"], "source_registration_unverified"
        )
        self.assertTrue(result["source_recovery_retryable"])
        self.assertEqual(self.reads, ["bounded"])
        self.assertEqual(self.committed, [])
        self.assertEqual(self.mutations, [])

    async def test_provenance_and_disable_do_not_require_a_native_snapshot(
        self,
    ) -> None:
        self.snapshot_error = AssertionError("unexpected_snapshot")
        for payload in (
            {"hash": creation.TORRENT_HASH, "source_name": "fixture"},
            {"hash": creation.TORRENT_HASH, "managed_queue": False},
        ):
            self.assertTrue(self.bridge.kodi_media_source(payload)["registered"])
        self.assertEqual(self.reads, [])
        self.assertFalse(
            self.catalog.state["sources"][creation.TORRENT_HASH]["managed_queue"]
        )


if __name__ == "__main__":
    unittest.main()
