# Copyright (C) 2026 alex-mextner
"""Exercise the isolated relay process, private IPC, actual HTTP and intent boundary."""

import contextlib
import http.client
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
from itertools import pairwise
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENTRY = ROOT / "scripts/host/ha_airplay_receiver.py"
FIXTURE = Path(__file__).with_name("fixture_receiver.py")
NONCE = "0123456789abcdef"
OTHER = "fedcba9876543210"
# One complete program and exactly one H264 random-access packet per chunk.
# These fixed transport bytes test process boundaries; real decodability is
# independently checked against native GStreamer output in test_relay_native.
PAT_PACKET = bytes.fromhex(
    "474000100000b00d0001c100000001e100e8f95e7dffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
)
PMT_PACKET = bytes.fromhex(
    "474100100002b0120001c10000e101f0001be101f0004fc43d1bffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
)
RAP_PACKET = bytes.fromhex(
    "474101300140000001e0000080800521000100010000000165ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
)
TS_PACKET = bytes.fromhex(
    "47010111ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
)
TS = PAT_PACKET + PMT_PACKET + RAP_PACKET + TS_PACKET * 4
NULL_PACKET = bytes.fromhex("471fff10") + b"\xff" * 184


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
        self.failures: dict[tuple[str, str], str] = {}
        self.action_times: list[tuple[dict[str, object], float]] = []
        self.start_entered = threading.Event()
        self.release_start = threading.Event()
        self.release_start.set()
        self.stop_entered = threading.Event()
        self.release_stop = threading.Event()
        self.release_stop.set()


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
        self.server.action_times.append((body, time.monotonic()))
        if body["operation"] == "start":
            self.server.start_entered.set()
            self.server.release_start.wait(5)
        failure = self.server.failures.get((body["session_id"], body["operation"]))
        if failure == "http_error":
            self.send_error(503)
            return
        if failure == "bad_status_line":
            self.connection.sendall(b"INVALID RESPONSE\r\n\r\n")
            self.close_connection = True
            return
        if failure == "delayed_stop":
            self.server.stop_entered.set()
            self.server.release_stop.wait(3)
        status = "cancelled" if body["operation"] == "stop" else self.server.status
        if failure == "malformed_status":
            status = []
        elif failure == "unacknowledged_stop":
            status = "pending"
        result = json.dumps(
            {
                "ok": failure != "negative",
                "status": status,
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
        self.host.release_stop.set()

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

    def start(self, session: str = NONCE, *, await_subscriber: bool = False) -> None:
        self.send(
            "start",
            session,
            video_codec="h264",
            audio_codec="aac",
            audio_input_ct=8,
            await_subscriber=await_subscriber,
        )

    def data(self, data: bytes = TS, session: str = NONCE) -> None:
        self.send("fixture-data", session, hex=data.hex())

    def feedback(self) -> bytes:
        self.send("fixture-feedback")
        raw = b""
        while not raw.endswith(b"\n"):
            chunk = self.control.recv(1024)
            if not chunk:
                self.fail("Native fixture closed before returning feedback")
            raw += chunk
        return bytes.fromhex(json.loads(raw)["feedback"])

    def operations(self, operation: str) -> list[dict[str, object]]:
        return [a for a in self.host.actions if a["operation"] == operation]

    def test_closed_probe_releases_its_slot_without_new_ts_or_owner_changes(
        self,
    ) -> None:
        """A fully closed reader cannot reserve a live slot indefinitely."""
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        url = self.url + "/airplay/" + NONCE + ".ts"
        first = urllib.request.urlopen(url, timeout=2)  # noqa: S310 - fixed loopback fixture.
        self.addCleanup(first.close)
        self.assertEqual(first.read(len(TS)), TS)
        with urllib.request.urlopen(url, timeout=2) as probe:  # noqa: S310 - fixed loopback fixture.
            self.assertEqual(probe.read(len(TS)), TS)

        def probe_retired() -> bool:
            self.log.seek(0)
            return "stage=stream_finished" in self.log.read()

        # Two existing four-second idle cycles permit a write and its TCP reset.
        # No subsequent source data or EOF is supplied to expose the closed peer.
        wait_until(probe_retired, timeout=10)
        self.assertEqual(self._health()["buffer_bytes"], len(TS))
        with urllib.request.urlopen(url, timeout=2) as rejoined:  # noqa: S310 - fixed loopback fixture.
            self.assertEqual(rejoined.read(len(TS)), TS)
            with self.assertRaises(urllib.error.HTTPError) as rejected:
                urllib.request.urlopen(url, timeout=2)  # noqa: S310 - fixed loopback fixture.
            self.assertEqual(rejected.exception.code, 503)
            rejected.exception.close()
            self.data(TS_PACKET)
            for _ in range(4):
                packet = first.read(188)
                if packet != NULL_PACKET:
                    break
            self.assertEqual(packet, TS_PACKET)
            self.assertEqual(rejoined.read(len(TS_PACKET)), TS_PACKET)
        self.assertEqual(len(self.operations("start")), 1)
        self.assertEqual(self.operations("stop"), [])
        self.assertTrue(Path(f"/proc/{self.child_pid}").exists())
        self.assertEqual(self._health()["state"], "streaming")

    def test_half_closed_request_keeps_receiving_idle_and_source_transport(
        self,
    ) -> None:
        """RFC 9112 section 9.6 permits a reader to half-close its request side."""
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        port = int(self.url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port), timeout=6) as client:
            client.sendall(
                f"GET /airplay/{NONCE}.ts HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
            )
            client.shutdown(socket.SHUT_WR)
            with http.client.HTTPResponse(client) as response:
                response.begin()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(len(TS)), TS)
                self.assertEqual(response.read(188), NULL_PACKET)
                self.assertEqual(self._health()["buffer_bytes"], len(TS))
                self.data(TS_PACKET)
                self.assertEqual(response.read(188), TS_PACKET)
        self.assertEqual(len(self.operations("start")), 1)
        self.assertEqual(self.operations("stop"), [])
        self.assertTrue(Path(f"/proc/{self.child_pid}").exists())

    def test_realtime_playlist_is_current_nonce_metadata_without_media_effects(
        self,
    ) -> None:
        self.start(await_subscriber=True)
        wait_until(lambda: self._health()["state"] == "pending")
        url = self.url + "/airplay/" + NONCE + ".m3u"
        expected = (
            "#EXTM3U\n"
            "#KODIPROP:isrealtimestream=true\n"
            "#KODIPROP:mimetype=video/mp2t\n"
            "#EXTINF:-1,AirPlay\n" + self.url + "/airplay/" + NONCE + ".ts\n"
        ).encode()
        for method in ("HEAD", "GET", "GET"):
            request = urllib.request.Request(url, method=method)  # noqa: S310 - fixed loopback fixture.
            with urllib.request.urlopen(request, timeout=1) as response:  # noqa: S310 - fixed loopback fixture.
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Content-Length"], str(len(expected)))
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.read(), b"" if method == "HEAD" else expected)
        self.assertEqual(self.host.actions, [])
        self.assertEqual(self.feedback(), b"")
        self.assertEqual(self._health()["buffer_bytes"], 0)
        self.data()
        wait_until(lambda: self.operations("start"))
        with urllib.request.urlopen(url, timeout=1) as response:  # noqa: S310 - fixed loopback fixture.
            self.assertEqual(response.read(), expected)
        self.assertEqual(self.feedback(), b"")
        self.send("end")
        wait_until(lambda: self._health()["state"] == "idle")
        with self.assertRaises(urllib.error.HTTPError) as retired:
            urllib.request.urlopen(url, timeout=1)  # noqa: S310 - fixed loopback fixture.
        self.assertEqual(retired.exception.code, 404)
        retired.exception.close()

    def test_head_describes_stream_without_waiting_for_media_or_waking(self) -> None:
        """Kodi metadata probes cannot consume streaming slots or trigger playback."""
        self.start()
        wait_until(lambda: self._health()["state"] == "pending")
        request = urllib.request.Request(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + NONCE + ".ts", method="HEAD"
        )
        for _ in range(3):
            with urllib.request.urlopen(request, timeout=1) as response:  # noqa: S310 - fixed loopback HTTP
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Content-Type"], "video/mp2t")
                self.assertEqual(response.headers["Accept-Ranges"], "none")
                self.assertEqual(response.read(), b"")
        self.assertEqual(self.host.actions, [])
        self.data()
        wait_until(lambda: self.operations("start"))
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + NONCE + ".ts", timeout=2
        ) as stream:
            self.assertEqual(stream.read(len(TS)), TS)

    def test_host_rejection_diagnostics_name_outcome_without_capabilities(self) -> None:
        """A real host rejection must be distinguishable from a native codec error."""
        self.host.failures[(NONCE, "start")] = "negative"
        self.start()
        self.data()
        wait_until(lambda: self.operations("stop"))
        output = (self.base / "process.log").read_text()
        self.assertIn(
            "stage=host_outcome operation=start status=playing ok=False", output
        )
        self.assertIn("stage=host_revoked status=playing ok=False", output)
        self.assertNotIn(NONCE, output)
        self.assertNotIn("fixture-only-token", output)
        self.assertNotIn("/airplay/", output)

    def test_seek_handover_keeps_child_and_rejects_old_buffer(self) -> None:
        """Seek replaces a native nonce while the old cancellation is still in flight."""
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        self.host.release_stop.clear()
        self.host.failures[(NONCE, "stop")] = "delayed_stop"
        self.send("end")
        self.assertTrue(self.host.stop_entered.wait(3))
        self.start(OTHER)
        wait_until(lambda: self._health()["state"] == "pending")
        self.data(session=NONCE)
        self.assertEqual(self._health()["buffer_bytes"], 0)
        self.data(session=OTHER)
        self.host.release_stop.set()
        wait_until(lambda: len(self.operations("start")) == 2)
        self.assertTrue(Path(f"/proc/{self.child_pid}").exists())
        with self.assertRaises(urllib.error.HTTPError) as retired:
            urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
                self.url + "/airplay/" + NONCE + ".ts", timeout=2
            )
        self.assertEqual(retired.exception.code, 404)
        retired.exception.close()
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + OTHER + ".ts", timeout=2
        ) as stream:
            self.assertEqual(stream.read(len(TS)), TS)
        self.assertNotIn(OTHER, {x["session_id"] for x in self.operations("stop")})

    def test_native_readiness_requires_real_get_and_matches_current_session(
        self,
    ) -> None:
        """A paused HLS source is released by its real subscriber, never by probes."""
        self.start(await_subscriber=True)
        self.data()
        wait_until(lambda: self.operations("start"))
        self.assertEqual(self.feedback(), b"")
        request = urllib.request.Request(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + NONCE + ".ts", method="HEAD"
        )
        with urllib.request.urlopen(request, timeout=1):  # noqa: S310 - fixed loopback HTTP
            pass
        self.assertEqual(self.feedback(), b"")
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + NONCE + ".ts", timeout=2
        ) as stream:
            self.assertEqual(stream.read(len(TS)), TS)
        packet = self.feedback()
        self.assertEqual(
            packet,
            b'J{"protocol":1,"event":"subscribed","session":"' + NONCE.encode() + b'"}',
        )
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + NONCE + ".ts", timeout=2
        ) as stream:
            self.assertEqual(stream.read(len(TS)), TS)
        self.assertEqual(self.feedback(), b"")

    def test_first_application_subscription_preserves_mux_prefix_before_random_access(
        self,
    ) -> None:
        """Leading mux packets survive even when the RAP arrives in a later IPC packet."""
        self.start(await_subscriber=True)
        leading = bytes.fromhex("47410210") + bytes(184)
        prefix = PAT_PACKET + PMT_PACKET + leading
        tail = RAP_PACKET + TS_PACKET * 4
        self.data(prefix)
        self.data(tail)
        self.send("eof")
        wait_until(lambda: self._health()["state"] == "draining")
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + NONCE + ".ts", timeout=2
        ) as stream:
            self.assertEqual(stream.read(), prefix + tail)

    def test_mirroring_subscriber_does_not_enqueue_native_feedback(self) -> None:
        """Legacy mirroring peers never receive packets they do not read."""
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + NONCE + ".ts", timeout=2
        ) as stream:
            self.assertEqual(stream.read(len(TS)), TS)
        self.assertEqual(self.feedback(), b"")
        self.assertEqual(self.operations("stop"), [])

    def test_failed_subscriber_receipt_revokes_instead_of_leaving_source_paused(
        self,
    ) -> None:
        """A broken private return path gives a bounded, observable cancellation."""
        self.start(await_subscriber=True)
        self.data()
        wait_until(lambda: self.operations("start"))
        self.send("fixture-close-feedback")
        self.assertEqual(json.loads(self.control.recv(100)), {"feedback_closed": True})
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + NONCE + ".ts", timeout=2
        ) as stream:
            self.assertEqual(stream.read(len(TS)), TS)
        wait_until(lambda: self.operations("stop"))
        wait_until(lambda: not Path(f"/proc/{self.child_pid}").exists())
        output = (self.base / "process.log").read_text()
        self.assertIn("stage=receiver_subscription_failed", output)
        self.assertNotIn(NONCE, output)
        self.assertEqual(self._health()["state"], "idle")

    def test_eof_disconnect_before_first_get_preserves_entire_tail(self) -> None:
        """A completed source needs no readiness ACK after its native peer exits."""
        self.start(await_subscriber=True)
        self.data()
        wait_until(lambda: self.operations("start"))
        tail = TS_PACKET * 7
        self.data(tail)
        self.send("eof")
        wait_until(lambda: self._health()["state"] == "draining")
        self.control.shutdown(socket.SHUT_WR)
        wait_until(lambda: not Path(f"/proc/{self.child_pid}").exists())
        self.assertEqual(self._health()["buffer_bytes"], len(TS + tail))
        self.assertIn(
            "stage=native_peer_finished reason=peer_eof errno=0",
            (self.base / "process.log").read_text(),
        )
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + NONCE + ".ts", timeout=2
        ) as stream:
            self.assertEqual(stream.read(len(TS + tail) + 1), TS + tail)
        self.assertEqual(self.operations("stop"), [])
        self.assertEqual(self._health()["state"], "draining")
        self.assertNotIn(
            "stage=receiver_subscription_failed",
            (self.base / "process.log").read_text(),
        )
        # A later stopped host status must still retire the retained session.
        self.host.status = "stopped"
        wait_until(lambda: self.operations("stop"), timeout=5)
        self.assertEqual([a["session_id"] for a in self.operations("stop")], [NONCE])
        self.assertEqual(self._health()["state"], "idle")
        self.assertEqual(self._health()["buffer_bytes"], 0)

    def test_natural_eof_drains_the_final_transport_without_stopping_kodi(self) -> None:
        """A short clip reaches HTTP EOF after its last bytes instead of being cleared."""
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        tail = TS_PACKET * 7
        self.data(tail)
        self.send("eof")
        wait_until(lambda: self._health()["state"] == "draining")
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + NONCE + ".ts", timeout=2
        ) as stream:
            self.assertEqual(stream.read(len(TS + tail) + 1), TS + tail)
        self.assertEqual(self.operations("stop"), [])
        self.assertTrue(Path(f"/proc/{self.child_pid}").exists())
        self.assertEqual(self._health()["state"], "draining")
        self.data(TS_PACKET * 7)
        self.assertEqual(self._health()["buffer_bytes"], len(TS + tail))
        self.host.status = "stopped"
        wait_until(lambda: self.operations("stop"), timeout=5)
        self.assertTrue(Path(f"/proc/{self.child_pid}").exists())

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

    def test_evicted_keyframe_waits_for_a_new_decodable_join(self) -> None:
        """A retained tail of delta packets must never be served as a fresh stream."""
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        self.data(TS_PACKET * 64)
        wait_until(lambda: self._health()["buffer_bytes"] == 188 * 64)
        with (
            self.assertRaises(urllib.error.HTTPError) as unavailable,
            urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
                self.url + "/airplay/" + NONCE + ".ts", timeout=6
            ),
        ):
            pass
        self.assertEqual(unavailable.exception.code, 503)
        self.data()
        wait_until(lambda: self._health()["buffer_bytes"] == len(TS))
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + NONCE + ".ts", timeout=2
        ) as stream:
            self.assertEqual(stream.read(len(TS)), TS)

    def test_invalid_program_crc_does_not_admit_a_decodable_join(self) -> None:
        """A RAP marker without a valid program table must not expose a broken stream."""
        self.start()
        broken = bytearray(TS)
        broken[20] ^= 1  # Last PAT CRC byte, inside the first TS packet.
        self.data(bytes(broken))
        wait_until(lambda: self.operations("start"))
        with (
            self.assertRaises(urllib.error.HTTPError) as unavailable,
            urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
                self.url + "/airplay/" + NONCE + ".ts", timeout=6
            ),
        ):
            pass
        self.assertEqual(unavailable.exception.code, 503)
        self.assertIsNone(self.process.poll())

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
        self.assertEqual(self._health()["state"], "streaming")
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback HTTP
            self.url + "/airplay/" + OTHER + ".ts", timeout=2
        ) as stream:
            self.assertEqual(stream.read(len(TS)), TS)
        self.assertNotIn(OTHER, {x["session_id"] for x in self.operations("stop")})

    def test_health_does_not_disclose_the_stream_capability(self) -> None:
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        health = self._health()
        self.assertEqual(health["state"], "streaming")
        self.assertNotIn("session_id", health)
        self.assertNotIn(NONCE, json.dumps(health))
        self.assertNotIn("fixture-only-token", json.dumps(health))

    def test_failed_stop_has_bounded_backoff_and_cannot_kill_a_new_session(
        self,
    ) -> None:
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        self.host.failures[(NONCE, "stop")] = "http_error"
        self.send("end")
        wait_until(lambda: self.operations("stop"))
        self.start(OTHER)
        self.data(session=OTHER)
        wait_until(lambda: len(self.operations("start")) == 2, timeout=3)
        self.assertTrue(Path(f"/proc/{self.child_pid}").exists())
        wait_until(lambda: self._health().get("host_stop_unconfirmed") == 1, timeout=10)
        attempts = [
            at
            for action, at in self.host.action_times
            if action["operation"] == "stop" and action["session_id"] == NONCE
        ]
        self.assertEqual(len(attempts), 4)
        for actual, minimum in zip(
            (b - a for a, b in pairwise(attempts)),
            (0.9, 1.9, 3.9),
            strict=True,
        ):
            self.assertGreaterEqual(actual, minimum)
        time.sleep(0.2)
        self.assertEqual(len(self.operations("stop")), 4)
        self.assertEqual(self._health()["state"], "streaming")
        self.send("pause", OTHER)
        wait_until(lambda: self.operations("pause"))
        self.assertTrue(Path(f"/proc/{self.child_pid}").exists())

    def test_exhausted_stop_is_rechecked_and_cleared_only_after_real_ack(self) -> None:
        """A recovered adapter frees uncertain capacity without restarting the relay."""
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        self.host.failures[(NONCE, "stop")] = "http_error"
        self.send("end")
        wait_until(lambda: self._health().get("host_stop_unconfirmed") == 1, timeout=10)
        self.assertEqual(len(self.operations("stop")), 4)
        self.start(OTHER)
        self.data(session=OTHER)
        wait_until(lambda: len(self.operations("start")) == 2)
        self.host.release_stop.clear()
        self.host.failures[(NONCE, "stop")] = "delayed_stop"
        self.assertTrue(self.host.stop_entered.wait(70))
        self.assertEqual(self._health()["host_stop_unconfirmed"], 1)
        attempts = [
            at
            for action, at in self.host.action_times
            if action["operation"] == "stop" and action["session_id"] == NONCE
        ]
        self.assertEqual(len(attempts), 5)
        self.assertGreaterEqual(attempts[-1] - attempts[-2], 59)
        self.host.release_stop.set()
        wait_until(lambda: self._health().get("host_stop_unconfirmed") == 0)
        self.assertEqual(self._health()["host_stop_pending"], 0)
        self.assertTrue(Path(f"/proc/{self.child_pid}").exists())
        self.assertEqual(self._health()["state"], "streaming")

    def test_accepted_stop_is_not_treated_as_a_revocation_acknowledgement(self) -> None:
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))
        self.host.failures[(NONCE, "stop")] = "unacknowledged_stop"
        self.send("end")
        wait_until(lambda: len(self.operations("stop")) >= 2)
        self.assertEqual(self._health()["host_stop_pending"], 1)
        self.assertEqual(self._health()["host_stop_unconfirmed"], 0)
        self.host.failures.pop((NONCE, "stop"))
        wait_until(lambda: self._health().get("host_stop_pending") == 0)
        self.assertEqual(self._health()["host_stop_unconfirmed"], 0)
        self.assertEqual(len(self.operations("stop")), 3)

    def test_late_failed_start_does_not_terminate_the_new_owner_on_the_same_child(
        self,
    ) -> None:
        self.host.release_start.clear()
        self.host.failures[(NONCE, "start")] = "negative"
        self.start()
        self.data()
        self.assertTrue(self.host.start_entered.wait(3))
        self.start(OTHER)
        self.data(session=OTHER)
        time.sleep(0.1)
        self.host.release_start.set()
        wait_until(lambda: len(self.operations("start")) == 2)
        self.assertTrue(Path(f"/proc/{self.child_pid}").exists())
        self.assertEqual(self._health()["state"], "streaming")
        self.send("pause", OTHER)
        wait_until(lambda: self.operations("pause"))
        self.assertNotIn(OTHER, {x["session_id"] for x in self.operations("stop")})

    def _failed_start_then_recover(self, failure: str) -> None:
        old_pid = self.child_pid
        self.host.failures[(NONCE, "start")] = failure
        self.start()
        self.data()
        wait_until(lambda: not Path(f"/proc/{old_pid}").exists(), timeout=5)
        self.control.close()
        self._connect_control()
        self.assertNotEqual(self.child_pid, old_pid)
        self.start(OTHER)
        self.data(session=OTHER)
        wait_until(lambda: len(self.operations("start")) == 2)
        self.assertIsNone(self.process.poll())
        self.assertEqual(self._health()["state"], "streaming")

    def test_failed_start_and_stop_do_not_spin_or_block_receiver_recovery(self) -> None:
        self.host.failures[(NONCE, "stop")] = "http_error"
        self._failed_start_then_recover("http_error")
        self.assertLessEqual(len(self.operations("stop")), 3)
        self.assertTrue(Path(f"/proc/{self.child_pid}").exists())

    def test_invalid_http_status_line_cannot_kill_the_host_action_worker(self) -> None:
        self._failed_start_then_recover("bad_status_line")

    def test_malformed_json_status_cannot_kill_the_host_action_worker(self) -> None:
        self._failed_start_then_recover("malformed_status")

    def test_idle_http_connections_do_not_allocate_unbounded_threads(self) -> None:
        baseline = len(list(Path(f"/proc/{self.process.pid}/task").iterdir()))
        clients = []
        try:
            for _ in range(
                24
            ):  # Stagger admission rather than testing the OS listen backlog.
                clients.append(
                    socket.create_connection(
                        ("127.0.0.1", int(self.url.rsplit(":", 1)[1])), timeout=2
                    )
                )
                time.sleep(0.02)
            time.sleep(0.2)
            observed = len(list(Path(f"/proc/{self.process.pid}/task").iterdir()))
            self.assertLessEqual(observed, baseline + 8)
        finally:
            for client in clients:
                client.close()
        wait_until(self._health)
        self.start()
        self.data()
        wait_until(lambda: self.operations("start"))

    def test_partial_http_headers_expire_before_request_dispatch(self) -> None:
        with socket.create_connection(
            ("127.0.0.1", int(self.url.rsplit(":", 1)[1])), timeout=1
        ) as client:
            client.settimeout(9.5)
            client.sendall(
                ("GET /health HTTP/1.1\r\nHost: " + self.url[7:] + "\r\n").encode()
            )
            started = time.monotonic()
            self.assertEqual(client.recv(1), b"")
            self.assertLess(time.monotonic() - started, 9)
        self.assertEqual(self.host.actions, [])

    def test_http_host_header_does_not_accept_a_rebound_domain(self) -> None:
        request = urllib.request.Request(  # noqa: S310 - fixed loopback URL
            self.url + "/health", headers={"Host": "untrusted.invalid"}
        )
        with self.assertRaises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(request, timeout=2)  # noqa: S310 - fixed loopback URL; no external DNS
        self.assertEqual(denied.exception.code, 400)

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
