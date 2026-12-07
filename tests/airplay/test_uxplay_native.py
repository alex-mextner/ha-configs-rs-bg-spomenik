# Copyright (C) 2026 alex-mextner
"""Exercise the actual UxPlay entrypoint without a household display."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path


class NativeReceiverTests(unittest.TestCase):
    """Catch accidental renderer startup or an unconnected export option."""

    def test_kodi_mode_opens_private_transport_and_remains_idle(self) -> None:
        """A discovery-only receiver must stay alive without emitting media."""
        binary = os.environ["UXPLAY_BIN"]
        with tempfile.TemporaryDirectory(prefix="uxplay-native-") as folder:
            path = Path(folder) / "control.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
                listener.bind(str(path))
                path.chmod(0o600)
                listener.listen(1)
                listener.settimeout(5)
                with (Path(folder) / "receiver.log").open("w+") as log:
                    process = subprocess.Popen(  # noqa: S603 — exact CI-built binary, no shell.
                        [
                            binary,
                            "-n",
                            "CI AirPlay",
                            "-m",
                            "02:00:00:00:29:01",
                            "-p",
                            "7100",
                            "-as",
                            "0",
                            "-vs",
                            "0",
                            "-kodi",
                            str(path),
                        ],
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
                    try:
                        connection = None
                        with contextlib.suppress(TimeoutError):
                            connection, _ = listener.accept()
                        if connection is None:
                            log.seek(0)
                            self.fail(
                                "Kodi export transport was not connected; actual entrypoint: "
                                + log.read(4096)
                            )
                        with connection:
                            connection.settimeout(3)
                            packet = connection.recv(4096)
                            self.assertEqual(packet[:1], b"J")
                            event = json.loads(packet[1:])
                            self.assertEqual(event, {"event": "idle", "protocol": 1})
                            try:
                                unexpected = connection.recv(4096)
                            except TimeoutError:
                                pass
                            else:
                                log.seek(0)
                                self.fail(
                                    f"Unexpected idle output/EOF {unexpected!r}: "
                                    + log.read(4096)
                                )
                            self.assertIsNone(
                                process.poll(), "Receiver exited while idle"
                            )
                            process.terminate()
                            self.assertEqual(process.wait(timeout=5), 0)
                    finally:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
