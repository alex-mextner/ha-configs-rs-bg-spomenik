# Copyright (C) 2026 alex-mextner
"""Native-CI contracts using the actual pinned ytdlpcast receiver source."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from urllib.request import urlopen
from uuid import uuid4

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_youtube_cast as cast  # noqa: E402 - standalone unittest discovery path
from ha_youtube_cast_runtime import (  # noqa: E402 - standalone unittest discovery path
    make_receiver,
)
from ha_youtube_cast_upstream import (  # noqa: E402 - standalone unittest discovery path
    load_upstream,
)


class PinnedPhoneReceiverTests(unittest.TestCase):
    """Fake only transport/playback, retaining the upstream protocol and queue."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.source_temp = tempfile.TemporaryDirectory(prefix="ytdlpcast-contract-")
        cls.addClassCleanup(cls.source_temp.cleanup)
        cls.source = Path(cls.source_temp.name)
        manifest = json.loads((HOST / "ha_youtube_cast_upstream.json").read_text())
        for name, expected in manifest["files"].items():
            url = (
                "https://raw.githubusercontent.com/"
                + manifest["repository"]
                + "/"
                + manifest["commit"]
                + "/"
                + name
            )
            with urlopen(url, timeout=20) as response:  # noqa: S310, RUF100 - Ruff 0.15/0.16 differ; fixed HTTPS pinned-source fixture
                payload = response.read(128 * 1024 + 1)
            if hashlib.sha256(payload).hexdigest() != expected:
                message = "Pinned ytdlpcast source digest mismatch"
                raise AssertionError(message)
            path = cls.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        cls.upstream = load_upstream(cls.source)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="phone-upstream-state-")
        self.addCleanup(self.temp.cleanup)
        self.backend = Mock()
        self.backend.ready.return_value = True
        self.backend.observe.return_value = cast.BackendStatus("pending")
        self.player = cast.GuardedPlayer(self.backend, str(uuid4()))
        self.session = Mock()
        self.session.online = True
        self.receiver = make_receiver(self.upstream, self.session, self.player)
        journal = cast.CommandJournal(Path(self.temp.name) / "commands.json")
        self.dispatcher = cast.CommandDispatcher(self.receiver, self.player, journal)

    def command(self, code, name, data) -> object:
        return self.upstream.protocol.Command(code, name, data)

    def test_real_pairing_and_remote_connection_never_wake(self) -> None:
        self.assertTrue(self.receiver.launch({"pairingCode": "contract-only-code"}))
        command = self.command(1, "remoteConnected", {"id": "phone", "name": "Pixel"})
        self.dispatcher.handle("connection", [command], bootstrap=False)
        self.session.register_pairing_code.assert_called_once_with("contract-only-code")
        self.backend.start.assert_not_called()
        self.backend.control.assert_not_called()

    def test_real_reconnect_playlist_cannot_reopen_video(self) -> None:
        command = self.command(2, "setPlaylist", {"videoId": "L_LUpnjgPso"})
        self.dispatcher.handle("connection", [command], bootstrap=True)
        self.dispatcher.handle("connection", [command], bootstrap=False)
        self.backend.start.assert_not_called()

    def test_real_live_playlist_selects_exact_source_once(self) -> None:
        command = self.command(
            3, "setPlaylist", {"videoId": "L_LUpnjgPso", "currentTime": "12"}
        )
        self.dispatcher.handle("connection", [command], bootstrap=False)
        self.dispatcher.handle("connection", [command], bootstrap=False)
        self.backend.start.assert_called_once()
        request = self.backend.start.call_args.args[0]
        self.assertEqual(request.video_id, "L_LUpnjgPso")
        self.assertEqual(request.start_seconds, 12)

    def test_real_preplay_volume_and_stop_leave_external_media_untouched(self) -> None:
        commands = [
            self.command(4, "setVolume", {"volume": "20", "muted": "false"}),
            self.command(5, "stopVideo", {}),
        ]
        self.dispatcher.handle("connection", commands, bootstrap=False)
        self.backend.control.assert_not_called()
        self.backend.start.assert_not_called()

    def test_real_protocol_deduplicates_lounge_sequence(self) -> None:
        identity = Mock()
        session = self.upstream.lounge.LoungeSession(
            identity, "contract", transport=Mock()
        )
        command = self.command(9, "setPlaylist", {"videoId": "L_LUpnjgPso"})
        self.assertEqual(session.accept([command]), [command])
        self.assertEqual(session.accept([command]), [])

    def test_loader_rejects_modified_upstream_source(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modified-cast-source-") as directory:
            altered = Path(directory)
            manifest = json.loads((HOST / "ha_youtube_cast_upstream.json").read_text())
            for name in manifest["files"]:
                destination = altered / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes((self.source / name).read_bytes())
            target = altered / "resources/lib/cast_receiver.py"
            target.write_bytes(target.read_bytes() + b"\n# changed\n")
            with self.assertRaises(cast.CastRejected):
                load_upstream(altered)

    def test_real_bind_pair_and_first_stream_response_accept_fresh_play(self) -> None:
        lounge = self.upstream.lounge
        identity = Mock()
        identity.device_id = str(uuid4())
        identity.screen_id = "contract-screen"
        identity.lounge_token = "contract-token"  # noqa: S105 - synthetic protocol fixture
        identity.token_due.return_value = False
        transport = Mock()

        def frame(events) -> str:
            payload = json.dumps(events)
            return str(self.upstream.protocol.utf16_length(payload)) + "\n" + payload

        opening = frame(
            [
                [0, ["c", "contract-connection"]],
                [1, ["S", "contract-global-session"]],
                [2, ["loungeStatus", {"devices": "[]"}]],
            ]
        )

        def response(_method, endpoint, **options: Any) -> tuple[int, str]:
            form = options.get("form")
            if endpoint == lounge.BIND and form == {"count": "0"}:
                return 200, opening
            return 200, ""

        transport.request.side_effect = response
        session = lounge.LoungeSession(identity, "contract", transport=transport)
        receiver = self.upstream.receiver.CastReceiver(session, self.player)
        journal = cast.CommandJournal(Path(self.temp.name) / "first-pair-commands.json")
        dispatcher = cast.CommandDispatcher(receiver, self.player, journal)
        # Pinned DIAL refuses pairing before the Lounge bind has succeeded.
        self.assertFalse(receiver.launch({"pairingCode": "contract-pair"}))
        initial = session.establish()
        dispatcher.handle(session.sid, initial, bootstrap=True)
        self.assertTrue(receiver.launch({"pairingCode": "contract-pair"}))
        self.backend.start.assert_not_called()
        payload = frame(
            [[3, ["setPlaylist", {"videoId": "L_LUpnjgPso", "currentTime": "12"}]]]
        )
        stream = Mock()
        stream.chunks.return_value = iter([payload[:7], payload[7:]])
        transport.open_stream.return_value = stream
        session.listen(
            lambda commands: dispatcher.handle(session.sid, commands, bootstrap=False)
        )
        self.backend.start.assert_called_once()
        request = self.backend.start.call_args.args[0]
        self.assertEqual(request.video_id, "L_LUpnjgPso")
        self.assertEqual(request.start_seconds, 12)
        stream.close.assert_called_once()

    def test_fresh_pair_grant_allows_first_explicit_bootstrap_play(self) -> None:
        command = self.command(7, "setPlaylist", {"videoId": "L_LUpnjgPso"})
        self.dispatcher.mark_pairing("fresh-connection")
        self.backend.start.assert_not_called()
        self.dispatcher.handle("fresh-connection", [command], bootstrap=True)
        self.backend.start.assert_not_called()
        live = self.command(8, "setPlaylist", {"videoId": "L_LUpnjgPso"})
        self.dispatcher.handle("fresh-connection", [live], bootstrap=False)
        self.backend.start.assert_called_once()
        self.dispatcher.handle("fresh-connection", [live], bootstrap=False)
        self.backend.start.assert_called_once()

    def _activate_queue(self) -> cast.CastRequest:
        command = self.command(
            30,
            "setPlaylist",
            {"videoIds": "L_LUpnjgPso,2rkB6CNfqJ4", "videoId": "L_LUpnjgPso"},
        )
        self.dispatcher.handle("queue-connection", [command], bootstrap=False)
        request = self.backend.start.call_args.args[0]
        self.backend.observe.return_value = cast.BackendStatus(
            "playing",
            cast.NativeProof(
                session_id=request.session_id,
                request_id=request.request_id,
                video_id=request.video_id,
                file_sha256="a" * 64,
                state=cast.PLAYING,
                position=5,
                duration=120,
                progressing=True,
                width=1920,
                height=1080,
                video_codec="h264",
                audio_codec="aac",
                audio_channels=2,
                volume=50,
                muted=False,
            ),
        )
        self.player.poll(self.receiver)
        self.assertEqual(self.receiver.active, request.video_id)
        return request

    def test_real_tick_preserves_cold_start_after_original_timeout(self) -> None:
        command = self.command(31, "setPlaylist", {"videoId": "L_LUpnjgPso"})
        self.dispatcher.handle("cold-connection", [command], bootstrap=False)
        request = self.backend.start.call_args.args[0]
        elapsed = 130
        self.assertGreater(elapsed, self.upstream.receiver.CastReceiver.RESOLVE_TIMEOUT)
        self.assertLess(elapsed, cast.START_TIMEOUT)
        self.receiver.tick(now=self.receiver.pending_since + elapsed)
        self.assertEqual(self.receiver.pending, request.video_id)
        self.receiver.on_started(ours=True)
        self.assertEqual(self.receiver.active, request.video_id)
        self.assertIsNone(self.receiver.pending)
        self.assertEqual(self.receiver.RESOLVE_TIMEOUT, cast.START_TIMEOUT)
        self.assertEqual(self.upstream.receiver.CastReceiver.RESOLVE_TIMEOUT, 90)

    def test_real_auto_next_rejection_keeps_receiver_available(self) -> None:
        previous = self._activate_queue()
        self.backend.observe.return_value = cast.BackendStatus("ended")
        self.backend.start.side_effect = cast.CastRejected("queue_parent_superseded")
        self.player.poll(self.receiver)
        rejected = self.backend.start.call_args.args[0]
        self.assertEqual(rejected.parent_request_id, previous.request_id)
        self.assertEqual(rejected.video_id, "2rkB6CNfqJ4")
        self.backend.control.assert_not_called()
        self.assertIsNone(self.receiver.active)
        self.assertIsNone(self.receiver.pending)
        self.assertIsNone(self.player.request)
        self.assertTrue(self.session.online)
        self.backend.start.side_effect = None
        self.backend.observe.return_value = cast.BackendStatus("pending")
        command = self.command(32, "setPlaylist", {"videoId": "W1NI3lfdMug"})
        self.dispatcher.handle("queue-connection", [command], bootstrap=False)
        self.assertEqual(self.backend.start.call_args.args[0].video_id, "W1NI3lfdMug")
        self.assertEqual(self.receiver.pending, "W1NI3lfdMug")

    def test_real_auto_next_unexpected_failure_is_not_hidden(self) -> None:
        self._activate_queue()
        self.backend.observe.return_value = cast.BackendStatus("ended")
        self.backend.start.side_effect = RuntimeError("contract-unexpected")
        with self.assertRaisesRegex(RuntimeError, "contract-unexpected"):
            self.player.poll(self.receiver)
