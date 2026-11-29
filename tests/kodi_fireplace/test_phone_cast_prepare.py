# Copyright (C) 2026 alex-mextner
"""Check cast manifests retain active playback and never escape their namespace."""

from __future__ import annotations

import hashlib
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_youtube_cast as cast  # noqa: E402 - standalone unittest discovery
import ha_youtube_cast_prepare as prepare  # noqa: E402 - standalone unittest discovery
from ha_youtube_cast_runtime import (  # noqa: E402 - standalone unittest discovery
    write_private_json,
)


class CastManifestTests(unittest.TestCase):
    """A failed replacement may not delete or stop delivery of the older active MPD."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cast-manifest-")
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.state.joinpath("requests").mkdir(mode=0o700)
        self.active, self.pending = str(uuid4()), str(uuid4())
        self.record = {
            "active": {"request": {"request_id": self.active}},
            "pending": {"request": {"request_id": self.pending}},
        }
        write_private_json(self.state / "playback.json", self.record)
        write_private_json(
            self.state / "current-request.json", {"request_id": self.pending}
        )

    def attempt(
        self, request_id: str, *, old: bool = False, incomplete: bool = False
    ) -> Path:
        directory = self.state / "requests" / request_id
        directory.mkdir(mode=0o700)
        write_private_json(
            directory / "owner.json",
            {
                "owner": "ha-youtube-cast",
                "version": 1,
                "request_id": request_id,
                "created_at": time.time() - (10 * 86400 if old else 0),
            },
        )
        if not incomplete:
            payload = b'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"></MPD>'
            manifest = directory / "manifest.mpd"
            manifest.write_bytes(payload)
            manifest.chmod(0o600)
            write_private_json(
                directory / "descriptor.json",
                {
                    "version": 1,
                    "namespace": "cast",
                    "request_id": request_id,
                    "manifest_file": str(manifest),
                    "manifest_sha256": hashlib.sha256(payload).hexdigest(),
                },
            )
        return directory

    def test_active_and_current_pending_can_read_but_old_attempt_cannot(self) -> None:
        self.attempt(self.active)
        self.attempt(self.pending)
        old = str(uuid4())
        self.attempt(old)
        for request_id in (self.active, self.pending):
            self.assertTrue(
                prepare.read_manifest(self.state, {"request_id": [request_id]})
            )
        with self.assertRaises(cast.CastRejected):
            prepare.read_manifest(self.state, {"request_id": [old]})

    def test_modified_manifest_and_noncanonical_query_fail_closed(self) -> None:
        directory = self.attempt(self.pending)
        self.assertTrue(
            prepare.read_manifest(self.state, {"request_id": [self.pending]})
        )
        for query in (
            {"request_id": [self.pending.upper()]},
            {"request_id": [self.pending, self.pending]},
            {"request_id": [self.pending], "path": ["/etc/passwd"]},
        ):
            with self.subTest(query=query), self.assertRaises(cast.CastRejected):
                prepare.read_manifest(self.state, query)
        directory.joinpath("manifest.mpd").write_bytes(b"modified")
        with self.assertRaises(cast.CastRejected):
            prepare.read_manifest(self.state, {"request_id": [self.pending]})

    def test_count_and_age_cleanup_preserve_active_pending_and_unknown(self) -> None:
        active = self.attempt(self.active, old=True)
        pending = self.attempt(self.pending, old=True)
        obsolete = self.attempt(str(uuid4()), old=True, incomplete=True)
        unknown = self.state / "requests" / str(uuid4())
        unknown.mkdir()
        unknown.joinpath("human-note").write_text("keep")
        prepare.cleanup(self.state, keep=0)
        self.assertTrue(active.exists())
        self.assertTrue(pending.exists())
        self.assertTrue(unknown.exists())
        self.assertFalse(obsolete.exists())

    def test_malformed_selection_skips_all_deletion(self) -> None:
        obsolete = self.attempt(str(uuid4()), old=True, incomplete=True)
        self.state.joinpath("playback.json").write_text("{broken")
        prepare.cleanup(self.state, keep=0)
        self.assertTrue(obsolete.exists())

    def test_current_unknown_directory_is_preserved_without_owner_marker(self) -> None:
        current = self.state / "requests" / self.pending
        current.mkdir()
        prepare.cleanup(self.state, keep=0)
        self.assertTrue(current.exists())

    def test_pending_removed_during_read_cannot_return_manifest(self) -> None:
        self.attempt(self.pending)
        original = prepare.allowed_request

        def changed(state, request_id) -> bool:
            permitted = original(state, request_id)
            self.record["pending"] = None
            write_private_json(self.state / "playback.json", self.record)
            return permitted

        with (
            patch.object(prepare, "allowed_request", side_effect=changed),
            self.assertRaises(cast.CastRejected),
        ):
            prepare.read_manifest(self.state, {"request_id": [self.pending]})
