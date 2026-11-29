"""Require real H264/AAC output from UxPlay callbacks, and no audio-only wake."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

ANCHOR = 1_000_000_000_000


def checked(command: list[str]) -> bytes:
    """Run a bounded codec fixture process only in the native CI job."""
    return subprocess.run(  # noqa: S603 — fixed fixture commands, no shell.
        command, check=True, capture_output=True, timeout=20
    ).stdout


def access_units(data: bytes) -> list[bytes]:
    """Split x264's explicit access-unit delimiters without decoding video."""
    starts = []
    offset = 0
    while (offset := data.find(b"\x00\x00\x00\x01", offset)) >= 0:
        if offset + 4 < len(data) and data[offset + 4] & 31 == 9:
            starts.append(offset)
        offset += 4
    return [data[a:b] for a, b in zip(starts, [*starts[1:], len(data)], strict=True)]


def audio_packets(data: bytes) -> list[bytes]:
    """Read ADTS length fields independently of the production receiver."""
    result = []
    cursor = 0
    while cursor < len(data):
        if data[cursor : cursor + 2] not in (b"\xff\xf1", b"\xff\xf9"):
            message = "Fixture is not ADTS"
            raise ValueError(message)
        size = ((data[cursor + 3] & 3) << 11) | (data[cursor + 4] << 3)
        size |= data[cursor + 5] >> 5
        if size < 7 or cursor + size > len(data):
            message = "Invalid fixture ADTS length"
            raise ValueError(message)
        result.append(data[cursor : cursor + size])
        cursor += size
    return result


def make_fixture(folder: Path) -> Path:
    """Generate our own moving video and audible tone for the actual codecs."""
    video = checked(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "2",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=30",
            "-t",
            "2",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-preset",
            "ultrafast",
            "-x264-params",
            "aud=1:keyint=30:min-keyint=30:bframes=0:scenecut=0",
            "-f",
            "h264",
            "pipe:1",
        ]
    )
    audio = checked(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=997:sample_rate=44100",
            "-t",
            "2",
            "-ac",
            "2",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-f",
            "adts",
            "pipe:1",
        ]
    )
    events = [
        (ANCHOR + index * 1_000_000_000 // 30, 1, payload)
        for index, payload in enumerate(access_units(video))
    ]
    events.extend(
        (ANCHOR + index * 1024 * 1_000_000_000 // 44100, 2, payload)
        for index, payload in enumerate(audio_packets(audio))
    )
    result = folder / "media.packets"
    with result.open("wb") as output:
        for pts, kind, payload in sorted(events, key=lambda value: value[0]):
            output.write(struct.pack("!BQI", kind, pts, len(payload)))
            output.write(payload)
    return result


class CallbackMediaTests(unittest.TestCase):
    """Verify the real callbacks rather than an imitation of the relay."""

    def capture(self, mode: str) -> tuple[list[dict[str, object]], bytes]:
        """Collect bounded typed output from the compiled callback driver."""
        with tempfile.TemporaryDirectory(prefix="uxplay-codec-") as folder_name:
            folder = Path(folder_name)
            fixture = make_fixture(folder)
            path = folder / "bridge.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
                listener.bind(str(path))
                path.chmod(0o600)
                listener.listen(1)
                listener.settimeout(5)
                with (folder / "driver.log").open("w+") as log:
                    process = subprocess.Popen(  # noqa: S603 — exact CI-built binary.
                        [
                            os.environ["UXPLAY_FIXTURE_BIN"],
                            str(path),
                            str(fixture),
                            mode,
                        ],
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
                    try:
                        connection, _ = listener.accept()
                        events = []
                        chunks = []
                        with connection:
                            connection.settimeout(10)
                            while True:
                                packet = connection.recv(65536)
                                if not packet:
                                    break
                                if packet[:1] == b"J":
                                    events.append(json.loads(packet[1:]))
                                elif packet[:1] == b"T":
                                    self.assertGreaterEqual(len(packet), 197)
                                    self.assertEqual((len(packet) - 9) % 188, 0)
                                    chunks.append(packet[9:])
                                else:
                                    self.fail("Unrecognized private output packet")
                        result = process.wait(timeout=5)
                        log.seek(0)
                        self.assertEqual(result, 0, log.read(8000))
                        return events, b"".join(chunks)
                    finally:
                        if process.poll() is None:
                            process.kill()
                        with contextlib.suppress(subprocess.TimeoutExpired):
                            process.wait(timeout=5)

    def test_audio_only_does_not_start_a_video_session(self) -> None:
        """Audio negotiation and packets must never acquire the projector."""
        events, transport = self.capture("audio")
        self.assertEqual(events, [{"event": "idle", "protocol": 1}])
        self.assertEqual(transport, b"")

    def test_real_callbacks_emit_decodable_video_and_audio(self) -> None:
        """Disconnected callback wiring, absent audio or bad timestamps must fail."""
        events, transport = self.capture("mirror")
        starts = [event for event in events if event["event"] == "start"]
        self.assertEqual(len(starts), 1, events)
        self.assertGreater(len(transport), 188 * 10)
        self.assertEqual(events[-1]["event"], "end")
        self.assertEqual(events[-1]["session"], starts[0]["session"])
        with tempfile.TemporaryDirectory(prefix="uxplay-demux-") as folder_name:
            path = Path(folder_name) / "actual.ts"
            path.write_bytes(transport)
            probe = json.loads(
                checked(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-count_frames",
                        "-show_streams",
                        "-of",
                        "json",
                        str(path),
                    ]
                )
            )
            streams = {stream["codec_type"]: stream for stream in probe["streams"]}
            self.assertEqual(streams["video"]["codec_name"], "h264")
            self.assertEqual(streams["audio"]["codec_name"], "aac")
            self.assertGreaterEqual(int(streams["video"]["nb_read_frames"]), 50)
            self.assertGreaterEqual(int(streams["audio"]["nb_read_frames"]), 70)
            difference = abs(
                float(streams["video"]["start_time"])
                - float(streams["audio"]["start_time"])
            )
            self.assertLess(
                difference, 0.1, "A/V share the original remote NTP timeline"
            )


if __name__ == "__main__":
    unittest.main()
