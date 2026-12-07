# Copyright (C) 2026 alex-mextner
"""Verify framed relay admission, joins, metadata and exact HTTP authority."""

from __future__ import annotations

import http.client
import io
import json
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/host"))
import ha_airplay_receiver as receiver  # noqa: E402

NONCE = "0123456789abcdef"
PID = 1234
HEADER = b"FLV\x01\x01\0\0\0\x09\0\0\0\0"
# These records exercise framing and lifecycle, not decoding. Actual original
# pictures, PTS and audio are checked by the hosted native/Kodi fixtures.
SPS = bytes.fromhex("6742c00dda05067e7c0440000003004000001e03c50aa8")
PPS = bytes.fromhex("68ce3c80")
AVCC = (
    b"\x01\x42\xc0\x0d\xff\xe1"
    + len(SPS).to_bytes(2, "big")
    + SPS
    + b"\x01"
    + len(PPS).to_bytes(2, "big")
    + PPS
)
CONFIG = receiver._flv_tag(9, 0, b"\x17\0\0\0\0" + AVCC)


def frame(timestamp: int = 0, size: int = 32) -> bytes:
    nal = b"\x65" + b"\x88" * (size - 1)
    return receiver._flv_tag(
        9, timestamp, b"\x17\x01\0\0\0" + len(nal).to_bytes(4, "big") + nal
    )


class Actions:
    """Record lifecycle dispatch without a media or power actor."""

    def __init__(self, *_args: object) -> None:
        self.calls = []

    def submit(self, operation: str, session: receiver.StreamSession) -> None:
        self.calls.append((operation, session.nonce, session.container))

    def diagnostics(self) -> dict[str, int]:
        return {"host_stop_pending": 0, "host_stop_unconfirmed": 0}

    def close(self) -> None:
        pass


class FlvSessionTests(unittest.TestCase):
    """Check complete records, source preservation and bounded ownership."""

    def session(self, *, await_subscriber: bool = False) -> receiver.StreamSession:
        return receiver.StreamSession(
            NONCE, PID, 128 * 1024, await_subscriber=await_subscriber, container="flv"
        )

    def test_complete_original_keyframe_is_the_first_admission(self) -> None:
        session = self.session()
        self.assertFalse(session.append(HEADER + CONFIG))
        picture = frame(size=70000)
        self.assertFalse(session.append(picture[:60000]))
        self.assertFalse(session.requested)
        self.assertEqual(len(session.index.points), 0)
        self.assertTrue(session.append(picture[60000:]))
        self.assertTrue(session.requested)
        cursor = session.cursor()
        self.assertIsNotNone(cursor)
        self.assertEqual(cursor[1], HEADER + CONFIG + picture)

    def test_codec_change_does_not_relabel_an_older_keyframe(self) -> None:
        session = self.session()
        picture = frame()
        self.assertTrue(session.append(HEADER + CONFIG + picture))
        replacement = receiver._flv_tag(
            9, 500, b"\x17\0\0\0\0" + AVCC[:3] + b"\x1e" + AVCC[4:]
        )
        self.assertFalse(session.append(replacement))
        self.assertEqual(session.cursor()[1], HEADER + CONFIG + picture)
        self.assertFalse(session.append(frame(850)))
        self.assertEqual(session.cursor()[1], HEADER + replacement + frame(850))

    def test_many_small_idrs_keep_one_bounded_codec_snapshot(self) -> None:
        session = self.session()
        metadata = receiver._flv_tag(18, 0, b"onMetaData" + b"x" * 12000)
        session.append(HEADER + metadata + CONFIG)
        for timestamp in range(80):
            session.append(frame(timestamp))
            self.assertEqual(len(session.index.points), 1)
        self.assertEqual(session.cursor()[1], HEADER + metadata + CONFIG + frame(79))
        self.assertLessEqual(len(session.index.points[0][2]), 3 * 16384 + 13)

    def test_clock_is_separate_data_and_never_changes_buffered_source(self) -> None:
        session = self.session()
        session.append(HEADER + CONFIG + frame(850))
        before = (session.size, list(session.chunks), list(session.index.points))
        clock = session.clock_tag()
        self.assertEqual(clock[0], 18)
        self.assertIn(b"onReceiverClock", clock)
        self.assertIn(b"lastSourceTimestampMillis", clock)
        self.assertEqual(
            before, (session.size, list(session.chunks), list(session.index.points))
        )
        parser = receiver.FlvParser(128 * 1024)
        self.assertEqual(parser.feed(HEADER + clock), [HEADER, clock])

    def test_finished_source_before_first_get_keeps_every_complete_record(self) -> None:
        session = self.session(await_subscriber=True)
        original = HEADER + CONFIG + frame() + frame(850)
        self.assertTrue(session.append(original))
        session.finish()
        cursor, output = session.cursor()
        while (item := session.read(cursor)) is not None:
            cursor, data = item
            output += data
        self.assertEqual(output, original)
        self.assertEqual(session.size, len(original))

    def test_subscription_follows_the_complete_initial_prefix(self) -> None:
        session = self.session(await_subscriber=True)
        leading_audio = receiver._flv_tag(8, 0, b"\xaf\x00\x12\x10")
        first = HEADER + CONFIG + leading_audio + frame()
        later = frame(850)
        session.append(first + later)
        session.finish()
        output = io.BytesIO()
        acknowledgements = []

        def acknowledge(active: receiver.StreamSession) -> None:
            self.assertIs(active, session)
            acknowledgements.append(output.getvalue())
            active.subscribed = True

        handler = object.__new__(receiver.StreamHandler)
        handler.server = SimpleNamespace(relay=SimpleNamespace(subscribed=acknowledge))
        handler.wfile = output
        with patch.object(handler, "_stream_headers"):
            handler._stream(session, session.cursor())
        self.assertEqual(acknowledgements, [first])
        self.assertEqual(output.getvalue(), first + later)

    def test_header_only_write_failure_preserves_initial_subscription(self) -> None:
        session = self.session(await_subscriber=True)
        original = HEADER + CONFIG + frame(size=70000)
        session.append(original)
        output = io.BytesIO()
        acknowledgements = []

        def fail_after_header(payload: bytes) -> None:
            output.write(payload[: len(HEADER)])
            raise ConnectionResetError

        handler = object.__new__(receiver.StreamHandler)
        handler.server = SimpleNamespace(
            relay=SimpleNamespace(subscribed=acknowledgements.append)
        )
        handler.wfile = SimpleNamespace(write=fail_after_header, flush=lambda: None)
        with patch.object(handler, "_stream_headers"):
            handler._stream(session, session.cursor())
        self.assertEqual(output.getvalue(), HEADER)
        self.assertEqual(acknowledgements, [])
        self.assertFalse(session.subscribed)
        self.assertEqual(session.cursor()[1], original)

    def test_partial_record_memory_is_bounded(self) -> None:
        parser = receiver.FlvParser(1024)
        parser.feed(HEADER)
        with self.assertRaises(ValueError):
            parser.feed(frame(size=1200)[:11])
        self.assertLessEqual(len(parser.pending), 1024)


class FlvHttpTests(unittest.TestCase):
    """Exercise exact format capabilities and idle data over real HTTP."""

    def setUp(self) -> None:
        self.actions_patch = patch.object(receiver, "HostActions", Actions)
        self.actions_patch.start()
        self.addCleanup(self.actions_patch.stop)
        self.config = SimpleNamespace(http_port=0, buffer_bytes=128 * 1024)
        self.relay = receiver.AirPlayRelay(self.config, lambda _pid: None)
        self.addCleanup(self.relay.close)
        self.server = receiver.StreamHTTP(self.relay)
        self.config.http_port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.relay.event(
            json.dumps(
                {
                    "protocol": 1,
                    "event": "start",
                    "session": NONCE,
                    "video_codec": "h264",
                    "container": "flv",
                }
            ).encode(),
            PID,
        )

    def stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(
        self, method: str, suffix: str
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=2
        )
        self.addCleanup(connection.close)
        connection.request(method, f"/airplay/{NONCE}.{suffix}")
        return connection, connection.getresponse()

    def send(self, data: bytes, container: str = "flv") -> None:
        self.relay.transport(bytes.fromhex(NONCE) + data, PID, container)

    def test_metadata_probes_are_read_only_and_format_is_exact(self) -> None:
        _, response = self.request("GET", "m3u")
        self.assertEqual(response.status, 200)
        playlist = response.read().decode()
        self.assertIn("#KODIPROP:mimetype=video/x-flv\n", playlist)
        self.assertIn("#KODIPROP:inputstream=inputstream.ha-airplay\n", playlist)
        self.assertIn(f"/airplay/{NONCE}.flv\n", playlist)
        _, response = self.request("HEAD", "ts")
        self.assertEqual(response.status, 404)
        _, response = self.request("HEAD", "flv")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "video/x-flv")
        self.assertEqual(self.relay.actions.calls, [])
        self.assertFalse(self.relay.active.requested)

    def test_only_matching_framed_media_can_request_host_start(self) -> None:
        self.send(HEADER + CONFIG)
        self.assertEqual(self.relay.actions.calls, [])
        self.send(frame(), "mpegts")
        self.assertEqual(self.relay.actions.calls, [])
        self.send(frame())
        self.assertEqual(self.relay.actions.calls, [("start", NONCE, "flv")])
        self.assertTrue(
            self.relay.stream_url(NONCE, self.relay.active.container).endswith(".flv")
        )

    def test_idle_http_emits_clock_only_between_complete_tags(self) -> None:
        self.send(HEADER + CONFIG + frame())
        _, response = self.request("GET", "flv")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.read(13), HEADER)
        tags = []
        for _ in range(3):
            header = response.read(11)
            self.assertEqual(len(header), 11)
            size = int.from_bytes(header[1:4], "big")
            body = response.read(size + 4)
            self.assertEqual(len(body), size + 4)
            self.assertEqual(int.from_bytes(body[-4:], "big"), size + 11)
            tags.append((header[0], body[:-4]))
        self.assertEqual([kind for kind, _ in tags], [9, 9, 18])
        self.assertIn(b"onReceiverClock", tags[-1][1])
        self.assertEqual(len(self.relay.active.chunks), 3)
