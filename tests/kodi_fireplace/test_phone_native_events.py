# Copyright (C) 2026 alex-mextner
"""Verify the Kodi callback observer never infers natural end from disappearance."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

ADDON = Path(__file__).resolve().parents[2] / "scripts/host/kodi/plugin.video.hayoutube"
sys.path.insert(0, str(ADDON))
import cast_events as events  # noqa: E402 - Kodi's installed addon import directory


class NativeEventTests(unittest.TestCase):
    """Use actual event identity code with private synthetic playback receipts."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="phone-kodi-events-")
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.request = str(uuid4())
        self.session = str(uuid4())
        self.file = events.MANIFEST_BASE + self.request
        self.row = {
            "request": {
                "request_id": self.request,
                "session_id": self.session,
                "video_id": "L_LUpnjgPso",
            },
            "phase": "playing",
            "file_sha256": events.digest(self.file),
            "open_sha256": events.digest(events.ADAPTER_BASE + self.request),
        }
        self.record = {"active": self.row, "pending": None}
        self.save()
        self.observer = events.NativeEndObserver(self.state)

    def save(self) -> None:
        path = self.state / "playback.json"
        path.write_text(json.dumps(self.record), encoding="utf-8")
        path.chmod(0o600)

    def test_restored_receipt_without_native_start_does_not_emit_end(self) -> None:
        self.assertIsNone(self.observer.ended())

    def test_natural_end_keeps_exact_native_file_and_request(self) -> None:
        self.observer.started(self.file)
        self.assertEqual(
            self.observer.ended(),
            {
                "event": "ended",
                "request_id": self.request,
                "session_id": self.session,
                "file_sha256": events.digest(self.file),
            },
        )
        self.assertIsNone(self.observer.ended())

    def test_stop_is_never_a_queue_completion(self) -> None:
        self.observer.started(self.file)
        self.observer.stopped()
        self.assertIsNone(self.observer.ended())

    def test_foreign_start_clears_previous_cast_identity(self) -> None:
        self.observer.started(self.file)
        self.observer.started("http://unrelated.invalid/rain.mp4")
        self.assertIsNone(self.observer.ended())

    def test_cancelled_receipt_cannot_emit_late_end(self) -> None:
        self.observer.started(self.file)
        self.record["active"] = None
        self.save()
        self.assertIsNone(self.observer.ended())

    def test_unowned_nonprivate_state_is_rejected(self) -> None:
        (self.state / "playback.json").chmod(0o644)
        self.observer.started(self.file)
        self.assertIsNone(self.observer.ended())

    def test_pending_adapter_identity_can_be_captured_before_first_progress(
        self,
    ) -> None:
        self.row["phase"] = "opening"
        self.record = {"active": None, "pending": self.row}
        self.save()
        path = events.ADAPTER_BASE + self.request
        self.observer.started(path)
        self.assertEqual(self.observer.ended()["file_sha256"], events.digest(path))

    def test_noncanonical_request_url_is_not_accepted(self) -> None:
        for file in (self.file + "&extra=1", self.file + "/", self.file.upper()):
            with self.subTest(file=file):
                self.observer.started(file)
                self.assertIsNone(self.observer.ended())
