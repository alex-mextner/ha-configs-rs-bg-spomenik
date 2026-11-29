# Copyright (C) 2026 alex-mextner
"""Typed phone intent and native-playback ownership for the upstream receiver."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal, NoReturn, Protocol
from uuid import UUID, uuid5

if TYPE_CHECKING:
    from collections.abc import Iterable

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
DIGEST = re.compile(r"[a-f0-9]{64}")
MAX_POSITION = 7 * 86400
MAX_JOURNAL_BYTES = 64 * 1024
MAX_CONNECTIONS = 64
MAX_COMMAND_SEQUENCE = 2**53
MAX_CONNECTION_ID = 512
START_TIMEOUT = 180
PAIRING_WINDOW = 30
PRIVATE_MODE = 0o600
PLAYING, PAUSED, LOADING, STOPPED = 1, 2, 3, 4
Phase = Literal[
    "pending", "playing", "paused", "stopped", "ended", "failed", "superseded"
]
Action = Literal["pause", "resume", "stop", "seek", "volume"]
ControlValue = float | tuple[int, bool] | None
MUTATIONS = frozenset(
    {
        "setPlaylist",
        "updatePlaylist",
        "play",
        "pause",
        "stopVideo",
        "seekTo",
        "setVolume",
        "next",
        "previous",
    }
)


class CastRejectedError(ValueError):
    """A fixed safe reason without tokens or provider response bodies."""


CastRejected = CastRejectedError


def reject(reason: str) -> NoReturn:
    """Reject an invalid or unowned operation."""
    raise CastRejected(reason)


def seconds(value: object) -> float:
    """Accept a finite nonnegative position within a bounded public video."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        reject("invalid_position")
    result = float(value)
    if not math.isfinite(result) or not 0 <= result <= MAX_POSITION:
        reject("invalid_position")
    return result


@dataclass(frozen=True)
class CommandIdentity:
    """Identity of one command in the established Lounge connection."""

    connection_id: str
    sequence: int

    def __post_init__(self) -> None:
        """Validate before this identity can reach a backend."""
        if (
            not isinstance(self.connection_id, str)
            or not 0 < len(self.connection_id) <= MAX_CONNECTION_ID
            or type(self.sequence) is not int
            or not 0 <= self.sequence <= MAX_COMMAND_SEQUENCE
        ):
            reject("invalid_command_identity")

    @property
    def connection_hash(self) -> str:
        """Keep raw Lounge session identifiers out of the replay journal."""
        return hashlib.sha256(self.connection_id.encode()).hexdigest()

    @property
    def command_id(self) -> str:
        """Provide a stable idempotency key for the durable backend."""
        value = f"{self.connection_hash}:{self.sequence}"
        return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class CastRequest:
    """One explicit play intent; start is the backend's only wake operation."""

    session_id: str
    request_id: str
    command_id: str
    video_id: str
    start_seconds: float
    parent_request_id: str | None = None


@dataclass(frozen=True)
class NativeProof:
    """Observed Kodi identity and media evidence, never an open acknowledgement."""

    session_id: str
    request_id: str
    video_id: str
    file_sha256: str
    state: int
    position: float
    duration: float
    progressing: bool
    width: int
    height: int
    video_codec: str
    audio_codec: str
    audio_channels: int
    volume: int
    muted: bool


@dataclass(frozen=True)
class BackendStatus:
    """Preparation phase with optional actual native evidence."""

    phase: Phase
    proof: NativeProof | None = None


class CastBackend(Protocol):
    """Implemented by the separately reviewed, authenticated host-action backend."""

    def ready(self) -> bool:
        """Check configuration/capability without waking or changing playback."""
        ...

    def start(self, request: CastRequest) -> None:
        """Deduplicate, fence and enqueue a bounded preparation/start operation."""
        ...

    def cancel(self, request: CastRequest) -> None:
        """Fence and reap only this pending preparation; do not stop active media."""
        ...

    def observe(self, request: CastRequest) -> BackendStatus:
        """Read actual native phase/evidence without taking ownership by guesswork."""
        ...

    def control(
        self,
        request: CastRequest,
        expected_file_sha256: str,
        action: Action,
        value: ControlValue,
    ) -> None:
        """Recheck identity and intent immediately before a bounded Kodi mutation."""
        ...


def matching_proof(request: CastRequest, proof: NativeProof | None) -> bool:
    """Require source/request identity and actual audiovisual properties."""
    if proof is None:
        return False
    identity = (
        proof.session_id == request.session_id
        and proof.request_id == request.request_id
        and proof.video_id == request.video_id
        and bool(DIGEST.fullmatch(proof.file_sha256))
    )
    media = (
        proof.width > 0
        and proof.height > 0
        and bool(proof.video_codec)
        and bool(proof.audio_codec)
        and proof.audio_channels > 0
        and proof.state in (PLAYING, PAUSED)
    )
    return identity and media


class GuardedPlayer:
    """Supply upstream's player interface without controls over foreign media."""

    def __init__(self, backend: CastBackend, session_id: str) -> None:
        """Start without ownership, even when Kodi already plays another source."""
        if str(UUID(session_id)) != session_id:
            reject("invalid_cast_session")
        self.backend = backend
        self.session_id = session_id
        self.command: CommandIdentity | None = None
        self.request: CastRequest | None = None
        self.file_sha256: str | None = None
        self.started_at = 0.0
        self.last_state: int | None = None
        self.last_volume: tuple[int, bool] | None = None
        self.cancellation_requested = False
        self.stop_requested = False
        self.pending_stop_event = False
        self.parent_request_id: str | None = None

    def play(self, video_id: str, position: float) -> None:
        """Wake only for a validated command or a proved owned queue continuation."""
        if self.command is None:
            reject("play_without_command")
        if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id):
            reject("invalid_video_id")
        position = seconds(position)
        if not self.backend.ready():
            reject("backend_not_ready")
        request = CastRequest(
            self.session_id,
            str(uuid5(UUID(self.session_id), self.command.command_id)),
            self.command.command_id,
            video_id,
            position,
            self.parent_request_id,
        )
        if self.request == request:
            return
        if self.request is not None:
            self.backend.cancel(self.request)
        started_at = time.monotonic()
        # An interrupted response is not evidence that admission failed.
        # Keep the exact request and reconcile it through bounded status.
        with suppress(OSError):
            self.backend.start(request)
        self.request = request
        self.file_sha256 = None
        self.last_state = None
        self.last_volume = None
        self.cancellation_requested = False
        self.stop_requested = False
        self.started_at = started_at

    def _proof(self) -> NativeProof | None:
        if (
            self.cancellation_requested
            or self.request is None
            or self.file_sha256 is None
        ):
            return None
        observed = self.backend.observe(self.request)
        proof = observed.proof
        if (
            observed.phase not in ("playing", "paused")
            or proof is None
            or not matching_proof(self.request, proof)
            or proof.file_sha256 != self.file_sha256
        ):
            return None
        return proof

    def _control(self, action: Action, value: ControlValue = None) -> None:
        proof = self._proof()
        if proof is not None and self.request is not None:
            self.backend.control(self.request, proof.file_sha256, action, value)

    def pause(self) -> None:
        """Pause only the current, proved cast item."""
        self._control("pause")

    def resume(self) -> None:
        """Resume the same owned paused item without demanding moving time."""
        self._control("resume")

    def seek(self, position: float) -> None:
        """Seek an owned item; malformed positions never reach Kodi."""
        self._control("seek", seconds(position))

    def stop(self) -> None:
        """Cancel pending work and stop only an exactly matched owned item."""
        if self.request is None:
            return
        self._control("stop")
        self.backend.cancel(self.request)
        self.stop_requested = True
        self.cancellation_requested = True

    def status(self) -> tuple[int, float, float]:
        """Report no foreign video's position to the phone."""
        proof = self._proof()
        if proof is not None:
            return proof.state, proof.position, proof.duration
        if self.request is not None and self.file_sha256 is None:
            return LOADING, 0, 0
        return STOPPED, 0, 0

    def volume(self) -> tuple[int, bool]:
        """Expose volume only from owned native proof."""
        proof = self._proof()
        return (proof.volume, proof.muted) if proof is not None else (0, True)

    def set_volume(self, level: int, muted: bool) -> None:  # noqa: FBT001 - upstream callback signature
        """Change volume only for an owned item, including a paused item."""
        if type(level) is not int or type(muted) is not bool:
            reject("invalid_volume")
        self._control("volume", (max(0, min(100, level)), muted))

    def notify(self, _phone_name: str, _event: str) -> None:
        """Do not place connection overlays over existing human playback."""

    def poll(self, receiver: Any) -> None:
        """Convert matching native observations into upstream lifecycle events."""
        if self.pending_stop_event:
            self.pending_stop_event = False
            receiver.on_stopped()
        if self.request is None:
            return
        observed = self.backend.observe(self.request)
        if observed.phase in ("failed", "superseded", "stopped", "ended"):
            self._finished(receiver, observed.phase)
            return
        proof = observed.proof
        if proof is None or not matching_proof(self.request, proof):
            if observed.phase in ("playing", "paused"):
                self._finished(receiver, "superseded")
            elif (
                self.file_sha256 is None
                and time.monotonic() - self.started_at >= START_TIMEOUT
            ):
                self._cancel_unconfirmed()
            return
        if not self.cancellation_requested:
            self._apply_proof(receiver, proof)

    def _apply_proof(self, receiver: Any, proof: NativeProof) -> None:
        if self.file_sha256 is None:
            if not proof.progressing or proof.state != PLAYING:
                if time.monotonic() - self.started_at >= START_TIMEOUT:
                    self._cancel_unconfirmed()
                return
            self.file_sha256 = proof.file_sha256
            self.last_state = proof.state
            receiver.on_started(ours=True)
        elif self.file_sha256 != proof.file_sha256:
            self._finished(receiver, "superseded")
            return
        elif proof.state != self.last_state:
            self.last_state = proof.state
            if proof.state == PAUSED:
                receiver.on_paused()
            else:
                receiver.on_resumed()
        volume = (proof.volume, proof.muted)
        if volume != self.last_volume:
            self.last_volume = volume
            receiver.on_volume_changed(*volume)

    def _cancel_unconfirmed(self) -> None:
        """Retain the request while the backend reconciles a possibly opened item."""
        if self.request is not None and not self.cancellation_requested:
            self.backend.cancel(self.request)
            self.cancellation_requested = True

    def _finished(self, receiver: Any, phase: Phase) -> None:
        previous = self.request
        was_owned = self.file_sha256 is not None
        if self.stop_requested and phase == "failed":
            phase = "stopped"
        if previous is not None:
            self.backend.cancel(previous)
        self.request = None
        self.file_sha256 = None
        self.last_state = None
        self.last_volume = None
        self.cancellation_requested = False
        self.stop_requested = False
        if phase == "superseded":
            receiver.on_started(ours=False)
        elif phase == "failed":
            receiver.on_failed("native_playback_unconfirmed")
        elif phase == "ended" and was_owned and previous is not None:
            self._advance_queue(receiver, previous)
        else:
            receiver.on_stopped()

    def _advance_queue(self, receiver: Any, previous: CastRequest) -> None:
        self.command = CommandIdentity("queue:" + previous.request_id, 0)
        self.parent_request_id = previous.request_id
        try:
            receiver.on_ended()
        except CastRejected:
            # An expected continuity refusal ends this queue, not the listener.
            # Cancellation fences only this attempted preparation, never media.
            if self.request is not None:
                self.backend.cancel(self.request)
            self.request = None
            self.file_sha256 = None
            self.last_state = None
            receiver.on_failed("queue_continuity_rejected")
        finally:
            self.command = None
            self.parent_request_id = None

    def close(self) -> None:
        """Fence pending work on service shutdown without stopping a live video."""
        if self.request is not None:
            self.backend.cancel(self.request)


class CommandJournal:
    """Persist per-connection sequence watermarks before dispatching mutations."""

    def __init__(self, path: Path) -> None:
        """Read a private bounded journal; malformed existing state fails closed."""
        self.path = path
        self.connections: dict[str, int] = {}
        if not path.exists() and not path.is_symlink():
            return
        metadata = path.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) != PRIVATE_MODE
        ):
            reject("journal_not_private")
        try:
            with path.open("rb") as stream:
                payload = stream.read(MAX_JOURNAL_BYTES + 1)
            data = json.loads(payload)
        except (OSError, ValueError):
            reject("journal_invalid")
        if len(payload) > MAX_JOURNAL_BYTES or not isinstance(data, dict):
            reject("journal_invalid")
        values = data.get("connections")
        if (
            type(data.get("version")) is not int
            or data["version"] != 1
            or not isinstance(values, dict)
        ):
            reject("journal_invalid")
        if len(values) > MAX_CONNECTIONS:
            reject("journal_invalid")
        for key, value in values.items():
            if not DIGEST.fullmatch(key) or type(value) is not int or value < 0:
                reject("journal_invalid")
        self.connections = values

    def claim(self, identity: CommandIdentity) -> bool:
        """Durably consume a command once; old sequences cannot regain control."""
        key = identity.connection_hash
        if identity.sequence <= self.connections.get(key, -1):
            return False
        updated = dict(self.connections)
        updated.pop(key, None)
        updated[key] = identity.sequence
        while len(updated) > MAX_CONNECTIONS:
            del updated[next(iter(updated))]
        self._write(updated)
        self.connections = updated
        return True

    def _write(self, updated: dict[str, int]) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".commands-", dir=self.path.parent)
        pending = Path(temporary)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"version": 1, "connections": updated}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            pending.replace(self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            pending.unlink(missing_ok=True)


class CommandDispatcher:
    """Keep reconnect restoration separate from an attributable new play command."""

    def __init__(
        self,
        receiver: Any,
        player: GuardedPlayer,
        journal: CommandJournal,
    ) -> None:
        """Create a dispatcher without any phone or media ownership."""
        self.receiver = receiver
        self.player = player
        self.journal = journal
        self.connection_id: str | None = None
        self.pairing: tuple[str, float] | None = None
        self.pairing_lock = Lock()

    def mark_pairing(self, connection_id: str) -> None:
        """Record successful fresh pairing on this already online connection."""
        with self.pairing_lock:
            self.pairing = (connection_id, time.monotonic() + PAIRING_WINDOW)

    def _fresh_pair_play(self, connection_id: str, name: str) -> bool:
        with self.pairing_lock:
            if name not in ("setPlaylist", "play") or self.pairing is None:
                return False
            paired, until = self.pairing
            if paired != connection_id or time.monotonic() > until:
                return False
            self.pairing = None
            return True

    def handle(
        self,
        connection_id: str,
        commands: Iterable[Any],
        *,
        bootstrap: bool,
    ) -> None:
        """Drop replay and unattributed bootstrap mutations before upstream dispatch."""
        if bootstrap or self.connection_id is None:
            self.connection_id = connection_id
        if connection_id != self.connection_id:
            return
        for command in commands:
            identity = CommandIdentity(connection_id, command.code)
            if not self.journal.claim(identity):
                continue
            if bootstrap and command.name in MUTATIONS:
                continue
            self.player.command = identity
            try:
                self.receiver.handle([command])
            except CastRejected:
                self.receiver.on_failed("playback_request_rejected")
            except OSError:
                # Keep discovery and the durable request alive during a bounded
                # transport outage; native observations determine completion.
                continue
            finally:
                self.player.command = None
