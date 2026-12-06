# Copyright (C) 2026 alex-mextner
"""Prove silent screen mirroring is decodable while the native sender remains live."""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path

from test_mux_callbacks import make_fixture
from test_relay_native import PlaybackServer

ROOT = Path(__file__).resolve().parents[2]


class FirstFrameServer(PlaybackServer):
    """Use a real HTTP decoder at the same URL the host would give Kodi."""

    def collect(self, url: str) -> None:
        """Require a decoded frame without EOF, an artificial read timeout or a file."""
        self.decoder_errors = b""
        try:
            with subprocess.Popen(  # noqa: S603 - exact loopback URL from authenticated fixture
                [
                    "/usr/bin/ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "debug",
                    "-threads",
                    "2",
                    # Match Kodi 21.2's H.264 TS input policy (0.5s analysis):
                    # https://sources.debian.org/src/kodi/2%3A21.2%2Bdfsg-4/xbmc/cores/VideoPlayer/DVDDemuxers/DVDDemuxFFmpeg.cpp/#L459
                    # Keep libavformat's scan_all_pmts=-1; the CLI otherwise forces 1.
                    "-f",
                    "mpegts",
                    "-scan_all_pmts",
                    "-1",
                    "-analyzeduration",
                    "500000",
                    "-i",
                    url,
                    "-map",
                    "0:v:0",
                    "-frames:v",
                    "1",
                    "-an",
                    "-f",
                    "framemd5",
                    "pipe:1",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as decoder:
                try:
                    self.transport, self.decoder_errors = decoder.communicate(timeout=8)
                except subprocess.TimeoutExpired:
                    decoder.kill()
                    self.transport, self.decoder_errors = decoder.communicate(timeout=2)
                    raise
                if decoder.returncode:
                    message = f"Live decoder exited with status {decoder.returncode}"
                    self.failure = RuntimeError(message)
        except (OSError, subprocess.SubprocessError) as error:
            self.failure = error
        finally:
            self.finished.set()


class MirrorLiveTests(unittest.TestCase):
    """Distinguish live mirroring from TS that becomes decodable only at teardown."""

    def setUp(self) -> None:
        """Run the exact native fixture as the authenticated relay child."""
        temporary = tempfile.TemporaryDirectory(prefix="airplay-mirror-live-")
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        fixture = make_fixture(self.folder, "video_only")
        binary = str(Path(os.environ["UXPLAY_FIXTURE_BIN"]).resolve())
        self.child_pid_path = self.folder / "native.pid"
        wrapper = self.folder / "receiver"
        wrapper.write_text(
            "#!" + sys.executable + "\nimport os,sys\n"
            "pipe=sys.argv[sys.argv.index('-kodi')+1]\n"
            "open("
            + repr(str(self.child_pid_path))
            + ", 'w').write(str(os.getpid()))\n"
            "binary=" + repr(binary) + "\n"
            "os.execv(binary,[binary,pipe,"
            + repr(str(fixture))
            + ",'video_only_live'])\n"
        )
        wrapper.chmod(0o700)
        runtime = self.folder / "runtime"
        runtime.mkdir(mode=0o700)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.host = FirstFrameServer()
        self.addCleanup(self.host.server_close)
        self.addCleanup(self.host.shutdown)
        threading.Thread(target=self.host.serve_forever, daemon=True).start()
        config = self.folder / "private.json"
        config.write_text(
            json.dumps(
                {
                    "runtime_directory": str(runtime),
                    "receiver": str(wrapper),
                    "receiver_arguments": [],
                    "host_url": f"http://127.0.0.1:{self.host.server_port}/kodi/airplay",
                    "token": "native-relay-fixture",
                    "http_port": port,
                    "name": "Live silent mirror",
                }
            )
        )
        config.chmod(0o600)
        self.log_path = self.folder / "receiver.log"
        self.log = self.log_path.open("w+")
        self.addCleanup(self.log.close)
        self.process = subprocess.Popen(  # noqa: S603 - fixed tracked isolated entrypoint
            [
                sys.executable,
                "-I",
                "-S",
                str(ROOT / "scripts/host/ha_airplay_receiver.py"),
                "--config",
                str(config),
            ],
            stdin=subprocess.DEVNULL,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )
        self.addCleanup(self.stop_receiver)

    def stop_receiver(self) -> None:
        """End this fixture's sender and relay with bounded cleanup."""
        self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)

    def live_snapshot(self, url: str) -> tuple[bytes, str]:
        """Collect at most 512 KiB within one second, without waiting for EOF."""
        location = urllib.parse.urlsplit(url)
        connection = http.client.HTTPConnection("127.0.0.1", location.port, timeout=1)
        deadline = time.monotonic() + 1
        data = bytearray()
        outcome = "deadline"
        try:
            connection.request("GET", location.path)
            transport = connection.sock
            remaining = deadline - time.monotonic()
            if transport is None or remaining <= 0:
                return bytes(data), outcome
            transport.settimeout(remaining)
            with connection.getresponse() as response:
                if response.status != 200:
                    return bytes(data), f"http_status_{response.status}"
                while len(data) < 512 * 1024:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    transport.settimeout(remaining)
                    chunk = response.read1(min(65536, 512 * 1024 - len(data)))
                    if not chunk:
                        outcome = "eof"
                        break
                    data.extend(chunk)
                else:
                    outcome = "byte_cap"
        except (OSError, http.client.HTTPException) as error:
            outcome = type(error).__name__
        finally:
            connection.close()
        return bytes(data), outcome

    def snapshot_probe(self, snapshot: bytes) -> list[str]:
        """Inspect the bounded file after failure; file EOF is not a live proof."""
        source = self.folder / "failure-live-snapshot.ts"
        source.write_bytes(snapshot)
        try:
            probe = subprocess.run(  # noqa: S603 - fixed ffprobe and private fixture snapshot
                [
                    "/usr/bin/ffprobe",
                    "-v",
                    "warning",
                    "-select_streams",
                    "v:0",
                    "-count_frames",
                    "-show_entries",
                    "stream=codec_name,nb_read_frames,start_pts,start_time,duration_ts,duration",
                    "-of",
                    "json",
                    str(source),
                ],
                check=False,
                capture_output=True,
                timeout=2,
            )
        except (OSError, subprocess.SubprocessError) as error:
            return ["snapshot_ffprobe_error=" + type(error).__name__]
        return [
            f"snapshot_ffprobe_returncode={probe.returncode}",
            "snapshot_ffprobe=" + probe.stdout.decode(errors="replace")[-4000:],
            "snapshot_ffprobe_errors=" + probe.stderr.decode(errors="replace")[-2000:],
        ]

    def failure_report(self) -> str:
        """Retain bounded counters, live bytes and decoder evidence after failure."""
        stdout_frames = sum(
            bool(line) and not line.startswith(b"#")
            for line in self.host.transport.splitlines()
        )
        lines = [
            "Live first-frame proof failed: " + type(self.host.failure).__name__,
            (
                f"decoder_stdout_bytes={len(self.host.transport)} "
                f"decoder_stdout_frames={stdout_frames} "
                f"decoder_finished={self.host.finished.is_set()}"
            ),
            self.log_path.read_text()[-8000:],
        ]
        starts = [a for a in self.host.actions if a["operation"] == "start"]
        if starts:
            url = str(starts[0]["url"])
            try:
                with urllib.request.urlopen(  # noqa: S310 - authenticated fixture loopback URL
                    urllib.parse.urljoin(url, "/health"), timeout=1
                ) as response:
                    health = json.loads(response.read(8192))
                lines.append("relay_health=" + json.dumps(health, sort_keys=True))
            except (OSError, ValueError) as error:
                lines.append("health_probe_error=" + type(error).__name__)
            snapshot, outcome = self.live_snapshot(url)
            lines.append(
                f"snapshot_bytes={len(snapshot)} snapshot_outcome={outcome} "
                f"first_ts_packets_hex={snapshot[: 188 * 4].hex()}"
            )
            lines.extend(self.snapshot_probe(snapshot))
        decoder = getattr(self.host, "decoder_errors", b"").decode(errors="replace")
        lines.append(
            re.sub(r"/airplay/[0-9a-f]{16}\.ts", "/airplay/<session>.ts", decoder)[
                -10000:
            ]
        )
        return "\n".join(lines)

    def test_silent_mirror_decodes_first_http_frame_before_sender_eof(self) -> None:
        """The sender holds open for twelve seconds; a frame must decode before that."""
        if not self.host.finished.wait(9) or self.host.failure is not None:
            self.fail(self.failure_report())
        frames = [
            line
            for line in self.host.transport.splitlines()
            if line and not line.startswith(b"#")
        ]
        self.assertEqual(len(frames), 1)
        self.assertEqual(
            len([a for a in self.host.actions if a["operation"] == "start"]), 1
        )
        self.assertFalse(any(a["operation"] == "stop" for a in self.host.actions))
        self.assertTrue(self.child_pid_path.is_file())
        os.kill(int(self.child_pid_path.read_text()), 0)
        self.assertIsNone(self.process.poll())
