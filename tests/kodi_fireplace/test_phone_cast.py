# Copyright (C) 2026 alex-mextner
"""Contract tests for phone commands and native media ownership."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_youtube_cast as cast  # noqa: E402 - standalone unittest discovery path


class PhoneCastTests(unittest.TestCase):
    """Phone discovery must not become a physical playback command."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="phone-cast-contract-")
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.backend = Mock()
        self.backend.ready.return_value = True
        self.backend.observe.return_value = cast.BackendStatus("pending")
        self.player = cast.GuardedPlayer(self.backend, str(uuid4()))
        self.receiver = Mock()

    def start(self, sequence=1, video_id="L_LUpnjgPso") -> cast.CastRequest:
        self.player.command = cast.CommandIdentity("connection-one", sequence)
        self.player.play(video_id, 0)
        self.player.command = None
        return self.backend.start.call_args.args[0]

    def proof(self, request, **changes: Any) -> cast.NativeProof:
        values = {
            "session_id": request.session_id,
            "request_id": request.request_id,
            "video_id": request.video_id,
            "file_sha256": "a" * 64,
            "state": 1,
            "position": 5.0,
            "duration": 3600.0,
            "progressing": True,
            "width": 1920,
            "height": 1080,
            "video_codec": "h264",
            "audio_codec": "aac",
            "audio_channels": 2,
            "volume": 80,
            "muted": True,
        }
        values.update(changes)
        return cast.NativeProof(**values)

    def activate(self) -> cast.CastRequest:
        request = self.start()
        self.backend.observe.return_value = cast.BackendStatus(
            "playing", self.proof(request)
        )
        self.player.poll(self.receiver)
        return request

    def test_unattributed_play_cannot_wake(self) -> None:
        with self.assertRaises(cast.CastRejected):
            self.player.play("L_LUpnjgPso", 0)
        self.backend.start.assert_not_called()

    def test_invalid_video_and_nonfinite_seek_cannot_wake(self) -> None:
        for video, seconds in (
            ("https://youtube.com/watch?v=L_LUpnjgPso", 0),
            ("../not-video", 0),
            ("L_LUpnjgPso", float("nan")),
            ("L_LUpnjgPso", float("inf")),
            ("L_LUpnjgPso", -1),
        ):
            with self.subTest(video=video, seconds=seconds):
                self.player.command = cast.CommandIdentity("live", 1)
                with self.assertRaises(cast.CastRejected):
                    self.player.play(video, seconds)
        self.backend.start.assert_not_called()

    def test_not_ready_backend_cannot_wake(self) -> None:
        self.backend.ready.return_value = False
        with self.assertRaises(cast.CastRejected):
            self.start()
        self.backend.start.assert_not_called()

    def test_only_explicit_play_reaches_backend_start(self) -> None:
        self.player.notify("phone", "connected")
        self.player.status()
        self.player.volume()
        self.player.pause()
        self.player.resume()
        self.player.seek(20)
        self.player.set_volume(15, muted=False)
        self.player.stop()
        self.backend.start.assert_not_called()
        self.backend.control.assert_not_called()
        request = self.start()
        self.assertEqual(request.video_id, "L_LUpnjgPso")
        self.assertEqual(request.start_seconds, 0)
        self.assertEqual(len(request.command_id), 64)

    def test_open_ack_without_native_progress_is_not_owned(self) -> None:
        request = self.start()
        self.backend.observe.return_value = cast.BackendStatus(
            "playing", self.proof(request, progressing=False)
        )
        self.player.poll(self.receiver)
        self.player.set_volume(20, muted=False)
        self.receiver.on_started.assert_not_called()
        self.backend.control.assert_not_called()

    def test_wrong_native_request_or_file_cannot_receive_controls(self) -> None:
        for change in (
            {"request_id": str(uuid4())},
            {"session_id": str(uuid4())},
            {"video_id": "2rkB6CNfqJ4"},
            {"file_sha256": "b" * 64},
            {"audio_channels": 0},
        ):
            with self.subTest(change=change):
                self.backend.reset_mock()
                self.receiver.reset_mock()
                self.player = cast.GuardedPlayer(self.backend, str(uuid4()))
                request = self.activate()
                self.receiver.on_started.assert_called_once_with(ours=True)
                self.backend.observe.return_value = cast.BackendStatus(
                    "playing", self.proof(request, **change)
                )
                self.player.pause()
                self.player.seek(30)
                self.player.set_volume(20, muted=False)
                self.backend.control.assert_not_called()

    def test_controls_include_current_file_hash_and_request(self) -> None:
        request = self.activate()
        self.player.seek(25)
        self.assertEqual(
            self.backend.control.call_args.args, (request, "a" * 64, "seek", 25.0)
        )

    def test_owned_pause_keeps_seek_and_resume_control_without_new_progress(
        self,
    ) -> None:
        request = self.activate()
        self.backend.observe.return_value = cast.BackendStatus(
            "paused", self.proof(request, state=2, progressing=False)
        )
        self.player.poll(self.receiver)
        self.player.seek(25)
        self.player.resume()
        self.assertEqual(
            [call.args for call in self.backend.control.call_args_list],
            [(request, "a" * 64, "seek", 25.0), (request, "a" * 64, "resume", None)],
        )

    def test_replacement_cancels_preparation_without_foreign_stop(self) -> None:
        first = self.start()
        second = self.start(sequence=2, video_id="2rkB6CNfqJ4")
        self.backend.cancel.assert_called_once_with(first)
        self.assertNotEqual(first.request_id, second.request_id)
        self.backend.control.assert_not_called()

    def test_pending_stop_fences_preparation_without_player_control(self) -> None:
        request = self.start()
        self.player.stop()
        self.backend.cancel.assert_called_once_with(request)
        self.backend.control.assert_not_called()

    def test_foreign_native_takeover_clears_phone_ownership(self) -> None:
        self.activate()
        self.backend.observe.return_value = cast.BackendStatus("superseded")
        self.player.poll(self.receiver)
        self.receiver.on_started.assert_any_call(ours=False)
        self.player.pause()
        self.backend.control.assert_not_called()

    def test_command_replay_survives_journal_reopen(self) -> None:
        path = self.state / "commands.json"
        journal = cast.CommandJournal(path)
        identity = cast.CommandIdentity("live-connection", 7)
        self.assertTrue(journal.claim(identity))
        self.assertFalse(journal.claim(identity))
        self.assertFalse(cast.CommandJournal(path).claim(identity))
        self.assertFalse(journal.claim(cast.CommandIdentity("live-connection", 6)))

    def test_malformed_journal_fails_closed(self) -> None:
        path = self.state / "commands.json"
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(cast.CastRejected):
            cast.CommandJournal(path)

    def test_bootstrap_replay_never_reaches_receiver(self) -> None:
        journal = cast.CommandJournal(self.state / "commands.json")
        receiver = Mock()
        dispatcher = cast.CommandDispatcher(receiver, self.player, journal)
        command = SimpleNamespace(
            code=1, name="setPlaylist", data={"videoId": "L_LUpnjgPso"}
        )
        dispatcher.handle("connection", [command], bootstrap=True)
        receiver.handle.assert_not_called()
        self.backend.start.assert_not_called()
        dispatcher.handle("connection", [command], bootstrap=False)
        receiver.handle.assert_not_called()

    def test_live_commands_receive_context_once(self) -> None:
        journal = cast.CommandJournal(self.state / "commands.json")
        receiver = Mock()
        seen = []
        receiver.handle.side_effect = lambda _commands: seen.append(self.player.command)
        dispatcher = cast.CommandDispatcher(receiver, self.player, journal)
        command = SimpleNamespace(
            code=2, name="setPlaylist", data={"videoId": "L_LUpnjgPso"}
        )
        dispatcher.handle("connection", [command], bootstrap=False)
        dispatcher.handle("connection", [command], bootstrap=False)
        self.assertEqual(seen, [cast.CommandIdentity("connection", 2)])
        self.assertIsNone(self.player.command)

    def test_reconnect_status_retains_identity_without_play(self) -> None:
        journal = cast.CommandJournal(self.state / "commands.json")
        receiver = Mock()
        dispatcher = cast.CommandDispatcher(receiver, self.player, journal)
        status = SimpleNamespace(code=3, name="loungeStatus", data={"devices": "[]"})
        dispatcher.handle("reconnected", [status], bootstrap=True)
        receiver.handle.assert_called_once_with([status])
        self.backend.start.assert_not_called()

    def test_owned_end_callback_grace_does_not_reuse_startup_timeout(self) -> None:
        self.activate()
        self.player.started_at = 0
        self.backend.observe.return_value = cast.BackendStatus("pending")
        self.player.poll(self.receiver)
        self.receiver.on_failed.assert_not_called()
        self.assertIsNotNone(self.player.request)
