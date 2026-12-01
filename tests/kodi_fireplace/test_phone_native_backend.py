# Copyright (C) 2026 alex-mextner
"""Pin concrete parsing, transient-read and settlement regressions from native review."""

from __future__ import annotations

import io
import json
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch
from uuid import uuid4

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_youtube_cast_prepare as prepare  # noqa: E402 - standalone discovery
import test_phone_cast_backend as fixture_module  # noqa: E402


class NativeBackendReviewTests(unittest.TestCase):
    """Keep source authority separate from temporary transport and local bookkeeping."""

    def setUp(self) -> None:
        self.fixture = fixture_module.HostBackendTests("runTest")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def test_temporary_read_deadline_preserves_active_cast_and_controls(self) -> None:
        fixture = self.fixture
        request = fixture.activate()
        original = fixture.host.rpc

        def unavailable(*_args: Any) -> None:
            fixture_module.cast.reject("request_deadline")

        fixture.host.rpc = unavailable
        self.assertEqual(fixture.controller.observe(request).phase, "pending")
        self.assertIsNotNone(fixture.controller.record["active"])
        fixture.host.rpc = original
        self.assertEqual(fixture.controller.observe(request).phase, "playing")
        fixture.controller.control(
            request, fixture_module.backend.digest(fixture.host.file), "pause", None
        )
        self.assertEqual(fixture.host.speed, 0)

    def test_malformed_native_objects_remain_pending_without_losing_ownership(
        self,
    ) -> None:
        fixture = self.fixture
        request = fixture.activate()
        original = fixture.host.rpc
        cases = (
            ("Player.GetItem", "item", []),
            ("Player.GetProperties", "time", []),
            ("Player.GetProperties", "totaltime", []),
            ("Player.GetProperties", "currentvideostream", ["invalid"]),
            ("Player.GetProperties", "currentaudiostream", ["invalid"]),
            ("Application.GetProperties", None, []),
        )
        for selected, field, value in cases:
            with self.subTest(method=selected, field=field):

                def malformed(
                    method, params, deadline, *, case=(selected, field, value)
                ) -> Any:
                    selected, field, value = case
                    result = original(method, params, deadline)
                    if method != selected:
                        return result
                    return value if field is None else {**result, field: value}

                with patch.object(fixture.host, "rpc", side_effect=malformed):
                    self.assertEqual(
                        fixture.controller.observe(request).phase, "pending"
                    )
                self.assertIsNotNone(fixture.controller.record["active"])
        self.assertEqual(fixture.controller.observe(request).phase, "playing")

    def test_superseded_active_row_revokes_its_adapter_selection(self) -> None:
        fixture = self.fixture
        request = fixture.activate()
        fixture.host.lease = "human-takeover"
        fixture.host.file = "human-new-movie.mp4"
        fixture.host.calls.clear()
        self.assertEqual(fixture.controller.observe(request).phase, "superseded")
        self.assertIsNone(fixture.controller.record["active"])
        current = json.loads((fixture.state / "current-request.json").read_text())
        self.assertNotEqual(current["request_id"], request.request_id)
        self.assertEqual(fixture.actor_calls(), [])

    def test_unmatched_fenced_open_does_not_block_the_next_explicit_preparation(
        self,
    ) -> None:
        fixture = self.fixture
        previous = fixture.opened()
        fixture.host.file = ""
        fixture.controller.cancel(previous)
        self.assertEqual(fixture.controller.record["pending"]["phase"], "stopping")
        following = replace(previous, request_id=str(uuid4()), command_id="b" * 64)
        fixture.host.calls.clear()
        fixture.controller.start(following)
        self.assertEqual(
            fixture.controller.record["pending"]["request"]["request_id"],
            following.request_id,
        )
        self.assertIn(previous.request_id, fixture.host.deliveries)
        self.assertFalse(fixture.host.deliveries[previous.request_id]["matched"])
        self.assertEqual(fixture.actor_calls(), [])

    def test_preparation_argv_accepts_a_real_leading_dash_video_identifier(
        self,
    ) -> None:
        fixture = self.fixture
        request = replace(fixture.request, video_id="-FlxM_0S2lA")
        expected = {"file": "synthetic-result", "video_id": request.video_id}
        prepared = Mock(return_value=expected)
        seen = []

        def child(command, **_options: Any) -> SimpleNamespace:
            script_index = next(
                i
                for i, value in enumerate(command)
                if str(value).endswith("ha_youtube_cast_prepare.py")
            )
            argv = command[script_index:]
            stdout = io.StringIO()
            with (
                patch.object(sys, "argv", argv),
                patch.object(prepare.provider, "SafeLog"),
                patch.object(prepare, "prepare_request", prepared),
                patch.object(prepare.signal, "signal"),
                patch.object(prepare.signal, "alarm"),
                redirect_stdout(stdout),
                redirect_stderr(io.StringIO()),
            ):
                result = prepare.main()
            seen.append(argv)
            return SimpleNamespace(
                returncode=result,
                communicate=lambda **_kw: (stdout.getvalue(), None),
            )

        state = Path.home() / ".config/ha-host-actions/youtube-cast"
        with (
            patch.object(prepare.subprocess, "Popen", child),
            patch.object(prepare, "reap"),
        ):
            result = prepare.prepare_subprocess(
                request, state, threading.Event(), time.monotonic() + 5
            )
        self.assertEqual(result, expected)
        self.assertEqual(prepared.call_args.args[0].video_id, request.video_id)
        self.assertEqual(len(seen), 1)
