#!/usr/bin/env python3
"""Own one UxPlay child and relay its real H.264/AAC transport stream into Kodi."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import http.server
import ipaddress
import json
import logging
import logging.handlers
import os
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType

_LOG = logging.getLogger("ha-airplay")
_NONCE = re.compile(r"[0-9a-f]{16}")
_STREAM_PATH = re.compile(r"/airplay/([0-9a-f]{16})\.ts")
_TS_SIZE = 188
_TS_SYNC = 0x47
_MAX_PACKET = 60160
_POLL_SECONDS = 3.0
_MAX_CONFIG_BYTES = 16384
_MIN_TOKEN_LENGTH = 8
_MIN_PORT = 1024
_MAX_PORT = 65535
_MAX_EVENT_BYTES = 4096
_MAX_HELLO_BYTES = 128
_MAX_RETIRED_SESSIONS = 128
_MAX_HOST_FAILURES = 2
_STABLE_CHILD_SECONDS = 30


def _error(message: str) -> ValueError:
    return ValueError(message)


def _private_path(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    correct_type = (
        stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    )
    if not correct_type or info.st_uid != os.getuid() or info.st_mode & 0o077:
        message = "Expected an owner-only regular configuration path"
        raise _error(message)


@dataclass(frozen=True)
class ReceiverConfig:
    """Keep all credentials in a private file and all media on loopback."""

    runtime_directory: Path
    receiver: Path
    receiver_arguments: tuple[str, ...]
    host_url: str
    token: str = field(repr=False)
    http_port: int = 8798
    buffer_bytes: int = 8 * 1024 * 1024
    name: str = "Проектор"

    @classmethod
    def read(cls, path: Path) -> ReceiverConfig:
        """Validate the trusted private configuration before opening any sockets."""
        _private_path(path)
        if path.stat().st_size > _MAX_CONFIG_BYTES:
            message = "Configuration exceeds the size limit"
            raise _error(message)
        data = json.loads(path.read_text())
        runtime = Path(data["runtime_directory"])
        _private_path(runtime, directory=True)
        binary = Path(data["receiver"])
        info = binary.lstat()
        if (
            not binary.is_absolute()
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid not in {0, os.getuid()}
            or info.st_mode & 0o022
            or not os.access(binary, os.X_OK)
        ):
            message = "Receiver must be an absolute trusted executable"
            raise _error(message)
        host_url = str(data["host_url"])
        cls._validate_host_url(host_url)
        args = data.get("receiver_arguments", [])
        if not isinstance(args, list) or any(not isinstance(v, str) for v in args):
            message = "Receiver arguments must be a list of strings"
            raise _error(message)
        token = data["token"]
        if (
            not isinstance(token, str)
            or len(token) < _MIN_TOKEN_LENGTH
            or "\n" in token
        ):
            message = "A valid private host-action token is required"
            raise _error(message)
        port, limit = (
            int(data.get("http_port", 8798)),
            int(data.get("buffer_bytes", 8 * 1024 * 1024)),
        )
        if (
            not _MIN_PORT <= port <= _MAX_PORT
            or not _TS_SIZE * 16 <= limit <= 32 * 1024 * 1024
        ):
            message = "Port or buffer limit is outside the supported range"
            raise _error(message)
        return cls(
            runtime,
            binary,
            tuple(args),
            host_url,
            token,
            port,
            limit,
            str(data.get("name", "Проектор")),
        )

    @staticmethod
    def _validate_host_url(url: str) -> None:
        parsed = urllib.parse.urlsplit(url)
        address = ipaddress.ip_address(parsed.hostname or "")
        if (
            parsed.scheme != "http"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path != "/kodi/airplay"
            or not (address.is_loopback or str(address) == "172.20.0.1")
        ):
            message = "Host actions must use the local authenticated AirPlay endpoint"
            raise _error(message)


class StreamSession:
    """Keep a bounded TS buffer and an atomic cancellation/dispatch boundary."""

    def __init__(self, nonce: str, pid: int, limit: int) -> None:
        """Initialize the owned lifecycle state and its bounded resources."""
        self.nonce, self.pid, self.limit = nonce, pid, limit
        self.condition = threading.Condition()
        self.chunks: deque[tuple[int, bytes]] = deque()
        self.size = 0
        self.sequence = 0
        self.closed = False
        self.requested = False
        self.dispatched = False
        self.failures = 0

    def append(self, payload: bytes) -> bool:
        """Return true once, when actual TS makes this session ready for playback."""
        with self.condition:
            if self.closed:
                return False
            self.chunks.append((self.sequence, payload))
            self.sequence += 1
            self.size += len(payload)
            while self.size > self.limit and self.chunks:
                self.size -= len(self.chunks.popleft()[1])
            first = not self.requested
            self.requested = True
            self.condition.notify_all()
            return first

    def begin_dispatch(self) -> bool:
        """Exclude a cancelled stream before the host receives any start request."""
        with self.condition:
            if self.closed:
                return False
            self.dispatched = True
            return True

    def close(self) -> bool:
        """Release all media immediately and report whether a host stop is necessary."""
        with self.condition:
            self.closed = True
            self.chunks.clear()
            self.size = 0
            self.condition.notify_all()
            return self.dispatched

    def cursor(self) -> int | None:
        """Find the beginning of the currently retained continuous stream."""
        with self.condition:
            if self.closed or not self.chunks:
                return None
            return self.chunks[0][0]

    def read(self, cursor: int) -> tuple[int, bytes] | None:
        """Disconnect a lagging client before transport packets are skipped."""
        with self.condition:
            self.condition.wait_for(
                lambda: self.closed or self.sequence > cursor, timeout=4
            )
            if self.closed:
                return None
            if not self.chunks:
                return cursor, b""
            if cursor < self.chunks[0][0]:
                return None
            offset = cursor - self.chunks[0][0]
            if offset >= len(self.chunks):
                return cursor, b""
            sequence, data = self.chunks[offset]
            return sequence + 1, data


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep the authentication header on the one configured local endpoint."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        """Refuse redirects rather than forwarding the private host-action token."""
        return


class HostActions:
    """Serialize media ownership operations, with cancellation ahead of new starts."""

    def __init__(self, relay: AirPlayRelay, config: ReceiverConfig) -> None:
        """Initialize the owned lifecycle state and its bounded resources."""
        self.relay, self.config = relay, config
        self.condition = threading.Condition()
        self.pending_start: StreamSession | None = None
        self.pending_control: tuple[str, StreamSession] | None = None
        self.pending_stops: OrderedDict[str, StreamSession] = OrderedDict()
        self.closing = False
        self.next_poll = time.monotonic() + _POLL_SECONDS
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        self.thread = threading.Thread(
            target=self._run, name="airplay-host-actions", daemon=True
        )
        self.thread.start()

    def submit(self, operation: str, session: StreamSession) -> None:
        """Coalesce controls while preserving every already-dispatched stop."""
        with self.condition:
            if operation == "start":
                self.pending_start = session
            elif operation == "stop":
                self._cancel_pending(session)
                if session.dispatched:
                    self.pending_stops[session.nonce] = session
            else:
                self.pending_control = operation, session
            self.condition.notify_all()

    def _cancel_pending(self, session: StreamSession) -> None:
        if self.pending_start is session:
            self.pending_start = None
        if self.pending_control and self.pending_control[1] is session:
            self.pending_control = None

    def _next(self) -> tuple[str, StreamSession] | None:
        with self.condition:
            while True:
                ready = self._pending_action()
                if ready is not None or self.closing:
                    return ready
                active = self.relay.active_dispatched()
                delay = max(0, self.next_poll - time.monotonic())
                if active is not None and delay == 0:
                    self.next_poll = time.monotonic() + _POLL_SECONDS
                    return "status", active
                self.condition.wait(timeout=delay if active is not None else None)

    def _pending_action(self) -> tuple[str, StreamSession] | None:
        if self.pending_stops:
            return "stop", self.pending_stops.popitem(last=False)[1]
        if self.pending_start is not None:
            session, self.pending_start = self.pending_start, None
            return "start", session
        if self.pending_control is not None:
            control, self.pending_control = self.pending_control, None
            return control
        return None

    def _request(self, operation: str, session: StreamSession) -> dict[str, object]:
        body = {"operation": operation, "session_id": session.nonce}
        if operation == "start":
            body["url"] = self.relay.stream_url(session.nonce)
        request = urllib.request.Request(  # noqa: S310 - validated local HTTP endpoint
            self.config.host_url,
            data=json.dumps(body).encode(),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-HA-Host-Token": self.config.token,
            },
        )
        with self.opener.open(request, timeout=4) as response:
            value = json.loads(response.read(65537))
        if not isinstance(value, dict) or value.get("session_id") != session.nonce:
            message = "Host response did not identify the requested AirPlay session"
            raise _error(message)
        return value

    def _execute(self, operation: str, session: StreamSession) -> None:
        if operation == "start" and not session.begin_dispatch():
            return
        if operation not in {"start", "stop"} and not self.relay.owns(session):
            return
        try:
            result = self._request(operation, session)
        except (OSError, ValueError) as error:
            _LOG.warning(
                "AirPlay host action %s failed: %s", operation, type(error).__name__
            )
            session.failures += 1
            if operation == "start" or session.failures >= _MAX_HOST_FAILURES:
                self.relay.revoke(session)
            return
        session.failures = 0
        if operation == "stop":
            return
        if result.get("ok") is not True or result.get("status") in {
            "cancelled",
            "failed",
            "stopped",
        }:
            self.relay.revoke(session)

    def _run(self) -> None:
        while True:
            action = self._next()
            if action is None:
                return
            self._execute(*action)

    def close(self) -> None:
        """Drain ownership cancellation and stop the otherwise idle action thread."""
        with self.condition:
            self.closing = True
            self.condition.notify_all()
        self.thread.join(timeout=9)


class AirPlayRelay:
    """Associate native events and stream bytes with one revocable media owner."""

    def __init__(
        self, config: ReceiverConfig, terminate_child: Callable[[int], None]
    ) -> None:
        """Initialize the owned lifecycle state and its bounded resources."""
        self.config, self.terminate_child = config, terminate_child
        self.lock = threading.RLock()
        self.active: StreamSession | None = None
        self.retired: OrderedDict[str, float] = OrderedDict()
        self.actions = HostActions(self, config)

    def stream_url(self, nonce: str) -> str:
        """Produce the exact nonce-scoped loopback URL accepted by the host bridge."""
        return f"http://127.0.0.1:{self.config.http_port}/airplay/{nonce}.ts"

    def owns(self, session: StreamSession) -> bool:
        """Check stream identity so old responses cannot reacquire playback."""
        with self.lock:
            return self.active is session and not session.closed

    def active_dispatched(self) -> StreamSession | None:
        """Keep host polling completely inactive until a real media start was sent."""
        with self.lock:
            active = self.active
            return (
                active
                if active is not None and active.dispatched and not active.closed
                else None
            )

    def _start(self, nonce: str, pid: int) -> None:
        old = None
        with self.lock:
            if nonce in self.retired:
                return
            if self.active is not None and self.active.nonce == nonce:
                return
            old = self.active
            self.active = StreamSession(nonce, pid, self.config.buffer_bytes)
        if old is not None:
            self.end(old)

    def event(self, payload: bytes, pid: int) -> None:
        """Accept only the pinned native protocol and known lifecycle operations."""
        if len(payload) > _MAX_EVENT_BYTES:
            return
        try:
            event = json.loads(payload)
        except (ValueError, UnicodeError):
            return
        if not isinstance(event, dict) or event.get("protocol") != 1:
            return
        nonce = event.get("session")
        if not isinstance(nonce, str) or _NONCE.fullmatch(nonce) is None:
            return
        operation = event.get("event")
        if operation == "start" and event.get("video_codec") == "h264":
            self._start(nonce, pid)
            return
        active = self.session(nonce)
        if active is None or active.pid != pid:
            return
        if operation in {"end", "error"}:
            self.end(active)
        elif operation in {"pause", "resume"} and active.requested:
            self.actions.submit(operation, active)

    def transport(self, packet: bytes, pid: int) -> None:
        """Require complete MPEG-TS packets from the currently owned native session."""
        if len(packet) < 8 + _TS_SIZE:
            return
        nonce, payload = packet[:8].hex(), packet[8:]
        if len(payload) > _MAX_PACKET or len(payload) % _TS_SIZE:
            return
        if any(payload[i] != _TS_SYNC for i in range(0, len(payload), _TS_SIZE)):
            return
        active = self.session(nonce)
        if active is None or active.pid != pid:
            return
        if active.append(payload):
            self.actions.submit("start", active)

    def session(self, nonce: str) -> StreamSession | None:
        """Return only the active matching stream; never an expired nonce."""
        with self.lock:
            active = self.active
            return (
                active
                if active is not None and active.nonce == nonce and not active.closed
                else None
            )

    def end(self, session: StreamSession) -> None:
        """Retire the nonce and clear media before sending its authenticated stop."""
        with self.lock:
            if self.active is session:
                self.active = None
            session.close()
            self.retired[session.nonce] = time.monotonic()
            while len(self.retired) > _MAX_RETIRED_SESSIONS:
                self.retired.popitem(last=False)
        self.actions.submit("stop", session)

    def revoke(self, session: StreamSession) -> None:
        """Terminate only the original receiver child after ownership is revoked."""
        self.end(session)
        self.terminate_child(session.pid)

    def disconnected(self, pid: int) -> None:
        """Release playback when the owning native IPC connection disappears."""
        with self.lock:
            active = self.active
        if active is not None and active.pid == pid:
            self.end(active)

    def health(self) -> dict[str, object]:
        """Expose local diagnostics without credentials or media content."""
        with self.lock:
            active = self.active
            if active is None:
                return {"state": "idle", "buffer_bytes": 0, "session_id": None}
            with active.condition:
                return {
                    "state": "streaming" if active.requested else "pending",
                    "buffer_bytes": active.size,
                    "session_id": active.nonce,
                }

    def close(self) -> None:
        """Close the active stream before draining host cancellation."""
        with self.lock:
            active = self.active
        if active is not None:
            self.end(active)
        self.actions.close()


class StreamHTTP(http.server.ThreadingHTTPServer):
    """Serve at most two streaming clients exclusively on IPv4 loopback."""

    daemon_threads = True

    def __init__(self, relay: AirPlayRelay) -> None:
        """Initialize the owned lifecycle state and its bounded resources."""
        self.relay = relay
        self.stream_slots = threading.BoundedSemaphore(2)
        super().__init__(("127.0.0.1", relay.config.http_port), StreamHandler)


class StreamHandler(http.server.BaseHTTPRequestHandler):
    """Deliver one continuous nonce-scoped transport stream with no redirects."""

    server: StreamHTTP

    def log_message(self, *_args: object) -> None:
        """Keep session URLs and private details out of access logs."""

    def do_GET(self) -> None:
        """Serve readiness diagnostics or an active transport stream."""
        self.connection.settimeout(8)
        if self.path == "/health":
            self._health()
            return
        match = _STREAM_PATH.fullmatch(self.path)
        active = self.server.relay.session(match[1]) if match else None
        cursor = active.cursor() if active is not None else None
        if active is None or cursor is None:
            self.send_error(404)
            return
        if not self.server.stream_slots.acquire(blocking=False):
            self.send_error(503)
            return
        try:
            self._stream(active, cursor)
        finally:
            self.server.stream_slots.release()

    def _health(self) -> None:
        raw = json.dumps(self.server.relay.health()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _stream(self, active: StreamSession, cursor: int) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            while (chunk := active.read(cursor)) is not None:
                cursor, payload = chunk
                if payload:
                    self.wfile.write(payload)
                    self.wfile.flush()
        except (OSError, TimeoutError):
            return


class NativeSocket:
    """Accept media only from the exact child PID over a private sequenced socket."""

    def __init__(
        self, path: Path, relay: AirPlayRelay, child_pid: Callable[[], int | None]
    ) -> None:
        """Initialize the owned lifecycle state and its bounded resources."""
        self.path, self.relay, self.child_pid = path, relay, child_pid
        self.stopping = threading.Event()
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        if path.exists():
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                message = "Refusing an unexpected existing native socket"
                raise _error(message)
            path.unlink()
        self.socket.bind(str(path))
        path.chmod(0o600)
        self.socket.listen(2)
        self.thread = threading.Thread(
            target=self._listen, name="airplay-native-ipc", daemon=True
        )
        self.thread.start()

    def _listen(self) -> None:
        while not self.stopping.is_set():
            try:
                connection, _ = self.socket.accept()
            except OSError:
                return
            with connection:
                self._peer(connection)

    def _peer(self, connection: socket.socket) -> None:
        credentials = connection.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
        pid, uid, _gid = struct.unpack("3i", credentials)
        if uid != os.getuid() or pid != self.child_pid():
            return
        try:
            self._packets(connection, pid)
        except OSError:
            pass
        finally:
            self.relay.disconnected(pid)
            self.relay.terminate_child(pid)

    @staticmethod
    def _hello(packet: bytes) -> bool:
        if packet[:1] != b"J" or len(packet) > _MAX_HELLO_BYTES:
            return False
        try:
            return json.loads(packet[1:]) == {"event": "idle", "protocol": 1}
        except (ValueError, UnicodeError):
            return False

    def _packets(self, connection: socket.socket, pid: int) -> None:
        hello = False
        while not self.stopping.is_set():
            packet, _ancillary, flags, _address = connection.recvmsg(65536)
            if not packet or flags & socket.MSG_TRUNC:
                return
            if not hello:
                hello = self._hello(packet)
                if not hello:
                    return
            elif packet[:1] == b"J":
                self.relay.event(packet[1:], pid)
            elif packet[:1] == b"T":
                self.relay.transport(packet[1:], pid)

    def close(self) -> None:
        """Stop accepting connections without touching other receiver processes."""
        self.stopping.set()
        with contextlib.suppress(OSError):
            self.socket.shutdown(socket.SHUT_RDWR)
        self.socket.close()
        self.path.unlink(missing_ok=True)


class ReceiverSupervisor:
    """Restart only this service's native child, with no media work while idle."""

    def __init__(self, config: ReceiverConfig) -> None:
        """Initialize the owned lifecycle state and its bounded resources."""
        self.config = config
        self.stop_event = threading.Event()
        self.condition = threading.Condition()
        self.child: subprocess.Popen[bytes] | None = None
        self.relay = AirPlayRelay(config, self.terminate_child)
        self.native = NativeSocket(
            config.runtime_directory / "receiver.sock", self.relay, self.child_pid
        )
        self.http = StreamHTTP(self.relay)
        self.http_thread = threading.Thread(
            target=self.http.serve_forever, name="airplay-loopback", daemon=True
        )

    def child_pid(self) -> int | None:
        """Wait for the newly spawned child to reach IPC admission."""
        with self.condition:
            self.condition.wait_for(
                lambda: self.child is not None or self.stop_event.is_set(), timeout=1
            )
            return self.child.pid if self.child is not None else None

    def terminate_child(self, pid: int) -> None:
        """Cancel only the matching native sender process."""
        with self.condition:
            child = self.child
            if child is None or child.pid != pid or child.poll() is not None:
                return
            child.terminate()
        threading.Thread(
            target=self._reap_cancelled, args=(child,), daemon=True
        ).start()

    @staticmethod
    def _reap_cancelled(child: subprocess.Popen[bytes]) -> None:
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()

    def signal_stop(self, _signum: int, _frame: FrameType | None) -> None:
        """Request an orderly stop and let the normal shutdown release ownership."""
        self.stop_event.set()
        with self.condition:
            child = self.child
            self.condition.notify_all()
        if child is not None:
            self.terminate_child(child.pid)

    def run(self) -> None:
        """Block on the child process rather than polling it continuously."""
        self.http_thread.start()
        backoff = 1.0
        try:
            while not self.stop_event.is_set():
                started = time.monotonic()
                self._run_child()
                backoff = (
                    1.0
                    if time.monotonic() - started >= _STABLE_CHILD_SECONDS
                    else min(60.0, backoff * 2)
                )
                self.stop_event.wait(backoff)
        finally:
            self.native.close()
            self.relay.close()
            self.http.shutdown()
            self.http.server_close()

    def _run_child(self) -> None:
        argv = [
            str(self.config.receiver),
            "-kodi",
            str(self.native.path),
            "-n",
            self.config.name,
            *self.config.receiver_arguments,
        ]
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True)  # noqa: S603 - validated private config; no shell
        child_started = time.monotonic()
        _LOG.info("stage=receiver_started pid=%d", child.pid)
        with self.condition:
            self.child = child
            self.condition.notify_all()
        if self.stop_event.is_set():
            self.terminate_child(child.pid)
        child.wait()
        _LOG.info(
            "stage=receiver_finished pid=%d rc=%d elapsed=%.3fs",
            child.pid,
            child.returncode,
            time.monotonic() - child_started,
        )
        self.relay.disconnected(child.pid)
        with self.condition:
            self.child = None


def main() -> int:
    """Run one locked receiver service from its owner-only configuration."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    config = ReceiverConfig.read(args.config)
    _LOG.info("stage=config_validated")
    lock_path = config.runtime_directory / "receiver.lock"
    descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        supervisor = ReceiverSupervisor(config)
        signal.signal(signal.SIGTERM, supervisor.signal_stop)
        signal.signal(signal.SIGINT, supervisor.signal_stop)
        supervisor.run()
    finally:
        os.close(descriptor)
    return 0


def logged_main() -> int:
    """Keep bounded private diagnostics without logging configuration or stream URLs."""
    started = time.monotonic()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    folder = Path(tempfile.mkdtemp(prefix=f"ha-airplay-{stamp}-", dir="/tmp"))
    os.umask(0o077)
    path = folder / "run.log"
    file_log = logging.handlers.RotatingFileHandler(
        path, maxBytes=512 * 1024, backupCount=2, encoding="utf-8"
    )
    console = logging.StreamHandler(sys.stderr)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[console, file_log],
        force=True,
    )
    _LOG.info("stage=start log=%s", path)
    status = 0
    try:
        status = main()
    except SystemExit as error:
        status = error.code if isinstance(error.code, int) else 1
    except KeyboardInterrupt:
        status = 130
        _LOG.info("stage=interrupted")
    except Exception as error:  # noqa: BLE001 - report safe frames without potentially secret exception text.
        status = 1
        _LOG.error("stage=failed error_class=%s", type(error).__name__)
        for frame in traceback.extract_tb(error.__traceback__):
            _LOG.error(
                "frame file=%s line=%d function=%s",
                Path(frame.filename).name,
                frame.lineno,
                frame.name,
            )
    finally:
        _LOG.info(
            "stage=complete rc=%d elapsed=%.3fs log=%s",
            status,
            time.monotonic() - started,
            path,
        )
        file_log.close()
    return status


if __name__ == "__main__":
    raise SystemExit(logged_main())
