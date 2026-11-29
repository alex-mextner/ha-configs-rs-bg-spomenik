"""Exercise the isolated relay process, private IPC, actual HTTP and intent boundary."""

import contextlib
import http.server
import json
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENTRY = ROOT / "scripts/host/ha_airplay_receiver.py"
FIXTURE = Path(__file__).with_name("fixture_receiver.py")
NONCE = "0123456789abcdef"
OTHER = "fedcba9876543210"
TS_PACKET = bytes([0x47, 0x40, 0x00, 0x10]) + b"\x00" * 184
TS = TS_PACKET * 7


def wait_until[T](predicate: Callable[[], T], timeout: float = 6) -> T:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    message = "Timed out waiting for an observable relay outcome"
    raise AssertionError(message)


class IntentServer(http.server.ThreadingHTTPServer):
    """Record HTTP requests at the real host-action boundary."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), IntentHandler)
        self.actions = []
        self.status = "playing"
        self.start_entered = threading.Event()
        self.release_start = threading.Event()
        self.release_start.set()


class IntentHandler(http.server.BaseHTTPRequestHandler):
    """Return explicit lifecycle outcomes and an optional delayed start."""

    def log_message(self, *_args: object) -> None:
        pass

    def do_POST(self) -> None:
        if self.path != "/kodi/airplay":
            self.send_error(404)
            return
        if self.headers.get("X-HA-Host-Token") != "fixture-only-token":
            self.send_error(403)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.actions.append(body)
        if body["operation"] == "start":
            self.server.start_entered.set()
            self.server.release_start.wait(5)
        result = json.dumps(
            {
                "ok": True,
                "status": self.server.status,
                "session_id": body["session_id"],
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError):
            self.wfile.write(result)


class ReceiverProcessTests(unittest.TestCase):
    """Check external relay behavior without importing its implementation."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="airplay-relay-boundary-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.host = IntentServer()
        self.addCleanup(self.host.server_close)
        self.addCleanup(self.host.shutdown)
        threading.Thread(target=self.host.serve_forever, daemon=True).start()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.control_path = self.base / "control.sock"
        runtime = self.base / "runtime"
        runtime.mkdir(mode=0o700)
        # Install the exact tracked peer like a trusted executable. Container
        # checkout archive permissions are not an installation contract.
        self.fixture = self.base / "receiver-fixture"
        self.fixture.write_bytes(FIXTURE.read_bytes())
        self.fixture.chmod(0o700)
        self.config = self.base / "config.json"
        self.config.write_text(
            json.dumps(
                {
                    "runtime_directory": str(runtime),
                    "receiver": str(self.fixture),
                    "receiver_arguments": ["--control", str(self.control_path)],
                    "host_url": f"http://127.0.0.1:{self.host.server_port}/kodi/airplay",
                    "token": "fixture-only-token",
                    "http_port": port,
                    "buffer_bytes": 188 * 64,
                    "name": "Test projector",
                }
            )
        )
        self.config.chmod(0o600)
        self.log = (self.base / "process.log").open("w+")
        self.addCleanup(self.log.close)
        self.process = subprocess.Popen(  # noqa: S603 - fixed interpreter and tracked fixture
            [sys.executable, "-I", "-S", str(ENTRY), "--config", str(self.config)],
            stdin=subprocess.DEVNULL,
            stdout=self.log,
            stderr=self.log,
            start_new_session=True,
        )
        self.addCleanup(self._stop_process)
        self._connect_control()

    def test_untrusted_receiver_mode_is_rejected_before_any_host_action(self) -> None:
        self._stop_process()
        self.fixture.chmod(0o777)
        before = list(self.host.actions)
        result = subprocess.run(  # noqa: S603 - fixed tracked entry and private fixture
            [sys.executable, "-I", "-S", str(ENTRY), "--config", str(self.config)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("error_class=ValueError", result.stderr)
        self.assertEqual(self.host.actions, before)

    def _stop_process(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(5)
        self.host.release_start.set()

    def _connect_control(self) -> None:
        def ready() -> socket.socket | bool:
            if self.process.poll() is not None:
                self.log.seek(0)
                self.fail(
                    "Receiver exited before private IPC was ready:\n" + self.log.read()
                )
            if not self.control_path.exists():
                return False
            control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            control.settimeout(2)
            try:
                control.connect(str(self.control_path))
            except (ConnectionRefusedError, FileNotFoundError):
                control.close()
                return False
            else:
                return control

        self.control = wait_until(ready)
        self.addCleanup(self.control.close)
        self.child_pid = int(self.control.recv(100))
        wait_until(self._health)

    def _health(self) -> dict[str, object] | bool:
        try:
            with urllib.request.urlopen(self.url + "/health", timeout=1) as response:  # noqa: S310 - fixed loopback HTTP
                return json.load(response)
        except (OSError, ValueError):
            return False

    def send(self, event: str, session: str = NONCE, **extra: object) -> None:
        item = {"event": event, "protocol": 1, "session": session, **extra}
        self.control.sendall((json.dumps(item) + "\n").encode())

    def start(self, session: str = NONCE) -> None:
        self.send(
            "start", session, video_codec="h264", audio_codec="aac", audio_input_ct=8
        )

    def data(self, data: bytes = TS, session: str = NONCE) -> None:
        self.send("fixture-data", session, hex=data.hex())

    def operations(self, operation: str) -> list[dict[str, object]]:
        return [a for a in self.host.actions if a["operation"] == operation]

    def test_discovery_and_start_metadata_do_not_wake_the_projector(self) -> None:
        self.start()
        time.sleep(0.3)
        self.assertEqual(self.host.actions, [])
        self.assertEqual(self._health()["buffer_bytes"], 0)

    def test_real_ts_starts_once_and_is_served_only_at_its_own_url(self) -> None:
        self.start()
        self.data()
        self.data()
        wait_until(lambda: self.operations("start"))
        self.assertEqual(len(self.operations("start")), 1)
        self.assertEqual(
            self.operations("start")[0]["url"],
            self.url + "/airplay/" + NONCE + ".ts",
        )
        with urllib.request.urlopen(self.url + "/airplay/" + NONCE + ".ts") as stream:  # noqa: S310 - fixed loopback HTTP
            self.assertEqual(stream.headers["Content-Type"], "video/mp2t")
            self.assertEqual(stream.read(len(TS)), TS)
        with self.assertRaises(urllib.error.HTTPError) as missing:
            urllib.request.urlopen(self.url + "/airplay/" + OTHER + ".ts")  # noqa: S310 - fixed loopback HTTP
        self.assertEqual(missing.exception.code, 404)

    def test_malformed_or_wrong_session_packets_cannot_start_media(self) -> None:
        self.start()
        self.data(b"invalid-ts")
        self.data(session=OTHER)
        time.sleep(0.3)
        self.assertEqual(self.operations("start"), [])
        self.assertEqual(self._health()["buffer_bytes"], 0)

    def test_end_during_inflight_start_revokes_that_exact_session(self) -> None:
        self.host.release_start.clear()
        self.start()
        self.data()
        self.assertTrue(self.host.start_entered.wait(3))
        self.send("end")
        wait_until(lambda: self._health()["state"] == "idle")
        self.host.release_start.set()
        wait_until(lambda: self.operations("stop"))
        self.assertEqual({x["session_id"] for x in self.operations("stop")}, {NONCE})
        self.assertEqual(len(self.operations("start")), 1)

    def test_pause_resume_and_late_old_end_keep_new_owner_intact(self) -> None:
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        self.send("pause")
        wait_until(lambda: self.operations("pause"))
        self.send("resume")
        wait_until(lambda: self.operations("resume"))
        self.send("end")
        wait_until(lambda: self.operations("stop"))
        self.start(OTHER)
        self.data(session=OTHER)
        wait_until(lambda: len(self.operations("start")) == 2)
        self.send("end", NONCE)
        time.sleep(0.1)
        self.assertEqual(self._health()["session_id"], OTHER)
        self.assertNotIn(OTHER, {x["session_id"] for x in self.operations("stop")})

    def test_revoked_host_ownership_terminates_only_the_receiver_child(self) -> None:
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        self.host.status = "cancelled"
        wait_until(lambda: not Path(f"/proc/{self.child_pid}").exists(), timeout=7)
        self.assertIsNone(self.process.poll())
        self.assertEqual(len(self.operations("start")), 1)

    def test_buffer_is_bounded_and_released_when_session_ends(self) -> None:
        self.start()
        for _ in range(100):
            self.data()
        wait_until(lambda: self.operations("start"))
        self.assertLessEqual(self._health()["buffer_bytes"], 188 * 64)
        self.send("end")
        wait_until(lambda: self._health()["state"] == "idle")
        self.assertEqual(self._health()["buffer_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
