# Copyright (C) 2026 alex-mextner
"""Verify full local bytes once and invalidate their attestation on any change."""

from __future__ import annotations

import hashlib
import os
import time
from typing import Any
from unittest.mock import Mock, patch

import test_rotation as fixtures
from source_fixtures import reviewed


class LocalAttestationTests(fixtures.FixtureBase):
    """Exercise real local files through normal explicit controller rotation."""

    def setUp(self) -> None:
        super().setUp()
        self.payloads = [
            b"recording A with its real audio",
            b"recording B with its real audio",
        ]
        self.paths = [self.root / "a.mp4", self.root / "b.mp4"]
        self.sources = []
        for index, (path, payload) in enumerate(
            zip(self.paths, self.payloads, strict=True)
        ):
            path.write_bytes(payload)
            self.sources.append(
                reviewed(
                    {
                        "id": "local-" + str(index),
                        "kind": "local",
                        "path": str(path),
                        "sha256": hashlib.sha256(payload).hexdigest(),
                        "title": path.name,
                    }
                )
            )
        self.hashed = []
        self.sha256 = hashlib.sha256
        self.after_hash_update = lambda: None

    def recording_digest(self, *args: Any, **kwargs: Any) -> Mock:
        """Observe actual content hashing, without replacing reads or digest checks."""
        digest = self.sha256(*args, **kwargs)
        wrapped = Mock(wraps=digest)

        def update(data) -> None:
            if data in self.payloads:
                self.hashed.append(data)
            digest.update(data)
            if data in self.payloads:
                self.after_hash_update()

        wrapped.update.side_effect = update
        return wrapped

    def player(self) -> Any:
        controller = fixtures.fireplace.FireplaceController(
            self.kodi.rpc,
            self.root / "owner.json",
            sources=self.sources,
            auto_monitor=False,
            operation_timeout=3,
            poll_interval=0.01,
            progress_interval=0.02,
            chooser=lambda _items: None,
        )
        self.controllers.append(controller)
        return controller

    def start_pair(self, controller) -> None:
        for index in range(2):
            proof = controller.start("local-attestation-" + str(index))
            self.assertEqual(proof["state"], "playing")
            self.assertEqual(self.kodi.file, str(self.paths[index]))

    def test_verified_bytes_survive_restart_without_another_full_read(self) -> None:
        with patch.object(hashlib, "sha256", side_effect=self.recording_digest):
            controller = self.player()
            self.start_pair(controller)
            controller.close()
            recovered = self.player()
            proof = recovered.start("third-explicit-command")
        self.assertEqual(proof["state"], "playing")
        self.assertEqual(self.kodi.file, str(self.paths[0]))
        self.assertEqual(self.hashed.count(self.payloads[0]), 1)
        self.assertEqual(self.hashed.count(self.payloads[1]), 1)
        cache = self.root / "fireplace-media-cache.json"
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)

    def test_same_size_change_with_restored_mtime_cannot_reuse_digest(self) -> None:
        controller = self.player()
        self.start_pair(controller)
        previous = self.paths[0].stat()
        self.paths[0].write_bytes(b"X" * len(self.payloads[0]))
        os.utime(self.paths[0], ns=(previous.st_atime_ns, previous.st_mtime_ns))
        count = sum(method == "Player.Open" for method, _ in self.kodi.calls)
        with self.assertRaises(fixtures.fireplace.FireplaceError):
            controller.start("changed-bytes")
        self.assertEqual(self.kodi.file, str(self.paths[1]))
        self.assertEqual(
            sum(method == "Player.Open" for method, _ in self.kodi.calls), count
        )

    def test_inode_replacement_requires_a_fresh_complete_digest(self) -> None:
        with patch.object(hashlib, "sha256", side_effect=self.recording_digest):
            controller = self.player()
            self.start_pair(controller)
            previous = self.paths[0].stat()
            replacement = self.root / "replacement.mp4"
            replacement.write_bytes(self.payloads[0])
            os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            replacement.replace(self.paths[0])
            self.assertNotEqual(previous.st_ino, self.paths[0].stat().st_ino)
            self.assertEqual(controller.start("new-inode")["state"], "playing")
        self.assertEqual(self.hashed.count(self.payloads[0]), 2)

    def test_nonprivate_cache_is_ignored_and_reverified(self) -> None:
        with patch.object(hashlib, "sha256", side_effect=self.recording_digest):
            controller = self.player()
            self.start_pair(controller)
            cache = self.root / "fireplace-media-cache.json"
            cache.chmod(0o644)
            self.assertEqual(controller.start("untrusted-cache")["state"], "playing")
        self.assertEqual(self.hashed.count(self.payloads[0]), 2)
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)

    def test_source_change_after_preparation_cannot_reach_open(self) -> None:
        original = self.kodi.rpc
        controller = None
        changed = False

        def rpc(method, params, deadline) -> Any:
            nonlocal changed
            if controller._target is not None and not changed:
                changed = True
                self.paths[0].write_bytes(b"X" * len(self.payloads[0]))
            return original(method, params, deadline)

        self.kodi.rpc = rpc
        controller = self.player()
        controller._sources = controller._sources[:1]
        with self.assertRaises(fixtures.fireplace.FireplaceError):
            controller.start("changed-after-hash")
        self.assertTrue(changed)
        self.assertFalse(any(method == "Player.Open" for method, _ in self.kodi.calls))

    def test_changed_while_hashing_never_becomes_verified(self) -> None:
        controller = self.player()
        controller._sources = controller._sources[:1]
        self.after_hash_update = lambda: self.paths[0].write_bytes(
            b"X" * len(self.payloads[0])
        )
        with (
            patch.object(hashlib, "sha256", side_effect=self.recording_digest),
            self.assertRaises(fixtures.fireplace.FireplaceError),
        ):
            controller.start("changed-during-full-read")
        self.assertFalse(any(method == "Player.Open" for method, _ in self.kodi.calls))
        self.assertFalse((self.root / "fireplace-media-cache.json").exists())

    def test_cancelled_full_read_does_not_write_a_successful_attestation(self) -> None:
        controller = self.player()
        controller._sources = controller._sources[:1]
        outcomes = []

        def cancel() -> None:
            outcomes.append(
                controller.cancel_preparation(controller.preparation_identity())
            )

        self.after_hash_update = cancel
        with (
            patch.object(hashlib, "sha256", side_effect=self.recording_digest),
            self.assertRaises(fixtures.fireplace.FireplaceError),
        ):
            controller.start("cancel-during-full-read")
        self.assertEqual(outcomes, [True])
        self.assertFalse(any(method == "Player.Open" for method, _ in self.kodi.calls))
        self.assertFalse((self.root / "fireplace-media-cache.json").exists())

    def test_expired_preparation_cannot_accept_even_a_valid_cache(self) -> None:
        controller = self.player()
        self.start_pair(controller)
        rotation = fixtures.fireplace._rotation
        with self.assertRaises(rotation.SourceUnavailable):
            rotation.resolve_local(
                self.sources[0],
                time.monotonic() - 1,
                controller._cancelled,
                cache=controller._local_cache,
            )

    def test_symlinked_cache_is_not_trusted(self) -> None:
        with patch.object(hashlib, "sha256", side_effect=self.recording_digest):
            controller = self.player()
            self.start_pair(controller)
            cache = self.root / "fireplace-media-cache.json"
            original = self.root / "foreign-cache.json"
            cache.replace(original)
            cache.symlink_to(original)
            self.assertEqual(controller.start("symlinked-cache")["state"], "playing")
        self.assertEqual(self.hashed.count(self.payloads[0]), 2)
        self.assertFalse(cache.is_symlink())
