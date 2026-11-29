# Copyright (C) 2026 alex-mextner
"""Host lifecycle around the pinned DIAL/Lounge receiver, independent of Kodi."""

from __future__ import annotations

import ipaddress
import json
import os
import queue
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ha_youtube_cast import (
    START_TIMEOUT,
    CastRejected,
    CommandDispatcher,
    CommandJournal,
    GuardedPlayer,
)

if TYPE_CHECKING:
    import logging
    import socket

    from ha_youtube_cast import CastBackend
    from ha_youtube_cast_upstream import Upstream

MAX_EVENTS = 128
MAX_COMMANDS = 128
MAX_HTTP_CLIENTS = 8
HTTP_TIMEOUT = 4
IDLE_INTERVAL = 1


def make_receiver(upstream: Upstream, session: Any, player: GuardedPlayer) -> Any:
    """Apply the shared cold-start budget to one unchanged upstream receiver."""

    class AdmissionReceiver(upstream.receiver.CastReceiver):
        def play(self, video_id: str, position: float) -> None:
            super().play(video_id, position)
            if player.request is not None:
                # Upstream reports twice before calling player.play. Its timer
                # must start at the same admission as the actual backend request.
                self.pending_since = player.started_at

        def tick(self, now: float | None = None) -> None:
            if self.pending and player.cancellation_requested:
                # Native settlement owns completion after an uncertain Open.
                return
            super().tick(now=now)

    receiver = AdmissionReceiver(session, player)
    receiver.RESOLVE_TIMEOUT = START_TIMEOUT
    return receiver


def write_private_json(path: Path, value: dict[str, Any]) -> None:
    """Publish one complete private state record without following a symlink."""
    if path.is_symlink():
        message = "state_symlink"
        raise CastRejected(message)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    pending = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        pending.replace(path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        pending.unlink(missing_ok=True)


def process_start(pid: int) -> str:
    """Read the kernel process generation, avoiding reused-PID liveness claims."""
    text = Path("/proc") / str(pid) / "stat"
    fields = text.read_text(encoding="utf-8").rsplit(")", 1)[1].split()
    return fields[19]


class LanHttpServer(ThreadingHTTPServer):
    """Bound the upstream DIAL handler to configured LAN peers and concurrency."""

    daemon_threads = True
    request_queue_size = MAX_HTTP_CLIENTS

    def __init__(self, address: tuple[str, int], handler: Any, network: Any) -> None:
        """Create an ordinary bounded HTTP server; no Kodi operation is available."""
        self.network = network
        self.slots = threading.BoundedSemaphore(MAX_HTTP_CLIENTS)
        super().__init__(address, handler)

    def verify_request(self, _request: socket.socket, client_address: Any) -> bool:
        """Accept only peers in the explicit installation LAN."""
        return ipaddress.ip_address(client_address[0]) in self.network

    def get_request(self) -> tuple[socket.socket, Any]:
        """Bound clients that send partial headers or a partial request body."""
        client, address = super().get_request()
        client.settimeout(HTTP_TIMEOUT)
        return client, address

    def process_request(self, request: socket.socket, client_address: Any) -> None:
        """Avoid an unbounded thread per DIAL connection."""
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(
        self, request: socket.socket, client_address: Any
    ) -> None:
        """Release the connection slot regardless of the upstream handler outcome."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, _request: Any, _client_address: Any) -> None:
        """Avoid raw protocol or pairing data in the default HTTP traceback."""


class PairingApp:
    """Use upstream DIAL pairing without allowing discovery to wake playback."""

    def __init__(
        self, receiver: Any, dispatcher: CommandDispatcher, backend: CastBackend
    ) -> None:
        """Keep registration and playback ownership separate."""
        self.receiver = receiver
        self.dispatcher = dispatcher
        self.backend = backend

    @property
    def name(self) -> str:
        """Return the single visible receiver name."""
        return self.receiver.name

    @property
    def uuid(self) -> str:
        """Reuse the persistent upstream screen identity."""
        return self.receiver.uuid

    def is_running(self) -> bool:
        """Describe Lounge availability, not projector power."""
        return self.receiver.is_running()

    def launch(self, form: dict[str, str]) -> bool:
        """Register a phone only when the actual backend and Lounge are ready."""
        session = self.receiver.session
        connection = session.sid
        if not self.backend.ready() or not session.online:
            return False
        if not self.receiver.launch(form):
            return False
        # A fresh selection can race with bind completion; mark only the same SID.
        if connection and session.sid == connection:
            self.dispatcher.mark_pairing(connection)
        return True

    def stop(self) -> None:
        """DIAL disconnect does not stop unrelated media or power the room down."""
        self.receiver.stop()


class ReceiverRuntime:
    """Coordinate upstream threads, a bounded command queue and native proof."""

    def __init__(
        self,
        upstream: Upstream,
        backend: CastBackend,
        config: dict[str, Any],
        log: logging.Logger,
    ) -> None:
        """Prepare private state without starting any listener or media action."""
        self.upstream = upstream
        self.backend = backend
        self.config = config
        self.log = log
        self.events: queue.Queue[tuple[Any, ...]] = queue.Queue(MAX_EVENTS)
        self.overflow = threading.Event()
        self.state = Path(config["state_directory"])
        self.identity = upstream.lounge.Identity.load(str(self.state / "identity.json"))
        self.player = GuardedPlayer(backend, self.identity.device_id)
        self.session = self._session()
        self.receiver = make_receiver(upstream, self.session, self.player)
        self.dispatcher = CommandDispatcher(
            self.receiver,
            self.player,
            CommandJournal(self.state / "commands.json"),
        )
        self.app = PairingApp(self.receiver, self.dispatcher, backend)
        self.worker = upstream.lounge.LoungeWorker(
            self.session,
            lambda commands: self._enqueue(
                "commands",
                self.session.sid,
                commands,
                False,  # noqa: FBT003 - typed command event data
            ),
            lambda online: self._enqueue("online", online),
        )
        self.dial: LanHttpServer | None = None
        self.dial_thread: threading.Thread | None = None
        self.ssdp: Any = None

    def _enqueue(self, *event: Any, bootstrap: bool | None = None) -> None:
        if bootstrap is not None:
            event = (*event, bootstrap)
        try:
            self.events.put_nowait(event)
        except queue.Full:
            self.overflow.set()

    def _session(self) -> Any:
        owner = self
        upstream_session = self.upstream.lounge.LoungeSession

        class TaggedSession(upstream_session):
            def establish(self, force_token: bool = False) -> list[Any]:  # noqa: FBT001, FBT002 - upstream callback signature
                commands = super().establish(force_token=force_token)
                owner._enqueue("commands", self.sid, commands, bootstrap=True)
                return []

        return TaggedSession(self.identity, self.config["receiver_name"])

    def _status(self, *, online: bool) -> None:
        write_private_json(
            self.state / "status.json",
            {
                "version": 1,
                "pid": os.getpid(),
                "process_start": process_start(os.getpid()),
                "online": online,
                "receiver_name": self.config["receiver_name"],
                "device_id": self.identity.device_id,
                "log_path": self.config.get("_log_path"),
            },
        )
        self.log.info("Lounge online=%s", online)

    def _start_discovery(self) -> None:
        network = ipaddress.ip_network(self.config["lan_cidr"])
        address = self.config["lan_address"]
        # The protocol handler remains the exact hash-pinned upstream code.
        self.dial = LanHttpServer(
            (address, 0),
            self.upstream.discovery._DialHandler,  # noqa: SLF001 - reviewed upstream handler contract
            network,
        )
        self.dial.app = self.app
        self.dial_thread = threading.Thread(
            target=self.dial.serve_forever,
            name="ha-youtube-dial",
            daemon=True,
        )
        self.dial_thread.start()
        upstream_ssdp = self.upstream.discovery.SsdpResponder

        class LanSsdp(upstream_ssdp):
            def _handle(self, datagram: bytes, peer: Any) -> None:
                if ipaddress.ip_address(peer[0]) in network:
                    super()._handle(datagram, peer)

        self.ssdp = LanSsdp(self.identity.device_id, self.dial.server_port)
        self.ssdp.start()
        self.log.info(
            "DIAL listening address=%s port=%s", address, self.dial.server_port
        )

    def _event(self, event: tuple[Any, ...]) -> None:
        if event[0] == "online":
            self._status(online=event[1])
        elif event[0] == "commands":
            _, connection, commands, bootstrap = event
            if len(commands) > MAX_COMMANDS:
                message = "command_batch_oversize"
                raise CastRejected(message)
            self.dispatcher.handle(connection, commands, bootstrap=bootstrap)

    def run(self, stopping: threading.Event) -> None:
        """Serve discovery while off; inspect Kodi only for pending/owned playback."""
        if not self.backend.ready():
            message = "backend_not_ready"
            raise CastRejected(message)
        self._status(online=False)
        try:
            self._start_discovery()
            self.worker.start()
            while not stopping.is_set():
                if self.overflow.is_set():
                    message = "command_queue_overflow"
                    raise CastRejected(message)
                try:
                    event = self.events.get(timeout=IDLE_INTERVAL)
                except queue.Empty:
                    event = ()
                if event:
                    self._event(event)
                self.player.poll(self.receiver)
                self.receiver.tick()
        finally:
            self._close()

    def _close(self) -> None:
        callbacks = [self.player.close, self.worker.stop]
        if self.ssdp is not None:
            callbacks.append(self.ssdp.stop)
        if self.dial is not None:
            callbacks.extend([self.dial.shutdown, self.dial.server_close])
        if self.dial_thread is not None:
            callbacks.append(lambda: self.dial_thread.join(timeout=3))
        if self.worker.ident is not None:
            callbacks.append(lambda: self.worker.join(timeout=5))
        callbacks.append(lambda: self._status(online=False))
        for callback in callbacks:
            try:
                callback()
            except Exception as error:  # noqa: BLE001 - sanitized lifecycle boundary
                self.log.error("cleanup failed exception=%s", type(error).__name__)  # noqa: TRY400 - never expose provider exception text
