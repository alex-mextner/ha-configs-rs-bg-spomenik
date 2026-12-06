# Copyright (C) 2026 alex-mextner
"""Prove silent screen mirroring is decodable while the native sender remains live."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from test_mux_callbacks import make_fixture
from test_relay_native import PlaybackServer

ROOT = Path(__file__).resolve().parents[2]


class FirstFrameServer(PlaybackServer):
    """Use a real HTTP decoder at the same URL the host would give Kodi."""

    def collect(self, url: str) -> None:
        """Require a decoded frame without EOF, an artificial read timeout or a file."""
        try:
            with subprocess.Popen(  # noqa: S603 - exact loopback URL from authenticated fixture
                [
                    "/usr/bin/ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-threads",
                    "2",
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
                    self.transport, errors = decoder.communicate(timeout=8)
                except subprocess.TimeoutExpired:
                    decoder.kill()
                    decoder.communicate(timeout=2)
                    raise
                if decoder.returncode:
                    message = "Live decoder failed: " + errors.decode(errors="replace")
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

    def test_silent_mirror_decodes_first_http_frame_before_sender_eof(self) -> None:
        """The sender holds open for twelve seconds; a frame must decode before that."""
        self.assertTrue(self.host.finished.wait(9), self.log_path.read_text())
        self.assertIsNone(self.host.failure, str(self.host.failure))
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
