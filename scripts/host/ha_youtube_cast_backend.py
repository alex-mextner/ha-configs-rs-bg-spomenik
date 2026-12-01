# Copyright (C) 2026 alex-mextner
"""
Bind phone intent to the authenticated bridge and verified native playback.

The bridge supplies the shared power/media-intent boundary. This module never
calls an unguarded startup route or claims that Kodi offers atomic conditional RPC.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID, uuid4

from ha_youtube_cast import (
    DIGEST,
    PAUSED,
    PLAYING,
    VIDEO_ID,
    BackendStatus,
    CastRejected,
    CastRequest,
    NativeProof,
    reject,
    seconds,
)
from ha_youtube_cast_runtime import write_private_json

if TYPE_CHECKING:
    from collections.abc import Callable

PROTOCOL_VERSION = 1
MAX_STATE_BYTES = 128 * 1024
MAX_RESPONSE_BYTES = 64 * 1024
MAX_TOKEN_BYTES = 4096
MAX_SEEN = 128
MAX_LEASE = 256
START_TIMEOUT = 170.0
NATIVE_PROOF_TIMEOUT = 20.0
END_EVENT_GRACE = 3.0
RPC_TIMEOUT = 5.0
PROGRESS_STEP = 0.25
MAX_VOLUME = 100
MIN_HEIGHT = 720
VOLUME_FIELDS = 2
MILLISECONDS = 1000
SECONDS_PER_MINUTE = 60
MINUTES_PER_HOUR = 60
PRIVATE_FILE = 0o600
PRIVATE_DIRECTORY = 0o700
BRIDGE_ORIGIN = "http://172.20.0.1:8787"
CONFLICT_STATUS = 409
MANIFEST_BASE_URL = BRIDGE_ORIGIN + "/kodi/cast/manifest"
ADAPTER_BASE_URL = "plugin://plugin.video.hayoutube/?namespace=cast&request_id="
LOG = logging.getLogger("ha-host-actions.cast")


def canonical_uuid(value: Any) -> str:
    """Reject alternate UUID spellings before they become paths or identities."""
    if not isinstance(value, str) or str(UUID(value)) != value:
        reject("invalid_request_identity")
    return value


def validate_request(request: CastRequest) -> None:
    """Validate every request again at the authenticated server boundary."""
    canonical_uuid(request.session_id)
    canonical_uuid(request.request_id)
    if request.parent_request_id is not None:
        canonical_uuid(request.parent_request_id)
    if not isinstance(request.command_id, str) or not DIGEST.fullmatch(
        request.command_id
    ):
        reject("invalid_command_identity")
    if not isinstance(request.video_id, str) or not VIDEO_ID.fullmatch(
        request.video_id
    ):
        reject("invalid_video_id")
    seconds(request.start_seconds)


def request_from_wire(value: Any) -> CastRequest:
    """Require exactly the typed request, without ignored caller parameters."""
    fields = {
        "session_id",
        "request_id",
        "command_id",
        "video_id",
        "start_seconds",
        "parent_request_id",
    }
    if not isinstance(value, dict) or set(value) != fields:
        reject("invalid_request")
    request = CastRequest(**value)
    validate_request(request)
    return request


def manifest_url(request_id: str) -> str:
    """Return a fixed authenticated route without an upstream signed URL."""
    return MANIFEST_BASE_URL + "?request_id=" + canonical_uuid(request_id)


def adapter_url(request_id: str) -> str:
    """Name the separately reviewed cast namespace in the existing adapter."""
    return ADAPTER_BASE_URL + canonical_uuid(request_id)


def kodi_time(value: float) -> dict[str, int]:
    """Serialize an absolute Kodi 21 time, not a relative seconds seek."""
    total = round(seconds(value) * MILLISECONDS)
    whole, milliseconds = divmod(total, MILLISECONDS)
    minutes, second = divmod(whole, SECONDS_PER_MINUTE)
    hours, minute = divmod(minutes, MINUTES_PER_HOUR)
    return {
        "hours": hours,
        "minutes": minute,
        "seconds": second,
        "milliseconds": milliseconds,
    }


def digest(value: str) -> str:
    """Keep signed/native item values out of durable receipts and logs."""
    return hashlib.sha256(value.encode()).hexdigest()


def private_json(path: Path) -> dict[str, Any]:
    """Read one owned, regular, bounded private state file."""
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != PRIVATE_FILE
    ):
        reject("cast_state_not_private")
    with path.open("rb") as stream:
        payload = stream.read(MAX_STATE_BYTES + 1)
    if len(payload) > MAX_STATE_BYTES:
        reject("cast_state_oversize")
    value = json.loads(payload)
    if not isinstance(value, dict):
        reject("cast_state_invalid")
    return value


class HostBinding(Protocol):
    """Implemented inside the bridge under its shared media-intent coordinator."""

    def ready(self) -> bool:
        """Check all deployed routes, adapter/provider and intent capability."""
        ...

    def claim(self, request: CastRequest, deadline: float) -> str:
        """
        Snapshot native/power intent and fence older opens, without waking.

        Wake and mutation must still match this original native baseline, so a
        newer human selection during preparation supersedes the pending cast.
        """
        ...

    def current(self, request: CastRequest, lease: str, deadline: float) -> bool:
        """Read the current media and power intent without changing either."""
        ...

    def wake(self, request: CastRequest, lease: str, deadline: float) -> None:
        """Use normal startup only after immediately checking this current lease."""
        ...

    def cancel(self, request: CastRequest, lease: str) -> None:
        """Fence shared admission for this exact pending request without actors."""
        ...

    def rpc(self, method: str, params: dict[str, Any], deadline: float) -> Any:
        """Read native Kodi through the existing bounded authenticated transport."""
        ...

    def mutate(  # noqa: PLR0913 - explicit guarded RPC boundary
        self,
        request: CastRequest,
        lease: str,
        expected_file_sha256: str | None,
        method: str,
        params: dict[str, Any],
        *,
        deadline: float,
    ) -> Any:
        """Recheck shared intent and expected native item immediately before RPC."""
        ...

    def settle(self, request: CastRequest, lease: str, deadline: float) -> str:
        """Reconcile an exact dispatched identity without replaying Open."""
        ...

    def ended(self, request: CastRequest, expected_file_sha256: str) -> bool:
        """Return true only for a correlated native natural-end event, never absence."""
        ...


def _thread(job: Callable[[], None]) -> threading.Thread:
    """Run cancellable preparation outside the receiver/HTTP request thread."""
    worker = threading.Thread(target=job, name="ha-youtube-cast-prepare", daemon=True)
    worker.start()
    return worker


def _prepare(
    request: CastRequest, state: Path, cancelled: threading.Event, deadline: float
) -> dict[str, Any]:
    from ha_youtube_cast_prepare import (  # noqa: PLC0415 - avoid the preparation dependency cycle on idle startup
        prepare_subprocess,
    )

    return prepare_subprocess(request, state, cancelled, deadline)


def native_object(value: Any) -> dict[str, Any]:
    """Treat malformed native JSON as an unavailable observation, never ownership."""
    if not isinstance(value, dict):
        reject("native_response_invalid")
    return value


class HostBackend:
    """Persist intent before preparation, and acquire control only after progress."""

    def __init__(
        self,
        state: Path,
        host: HostBinding,
        *,
        prepare: Callable[..., dict[str, Any]] = _prepare,
        launch: Callable[[Callable[[], None]], threading.Thread | None] = _thread,
    ) -> None:
        """Restore receipts without replaying, waking or controlling native media."""
        self.state, self.host = state, host
        self.prepare, self.launch = prepare, launch
        self.lock = threading.RLock()
        self.read_lock = threading.Lock()
        self.cancelled: dict[str, threading.Event] = {}
        self.last_position: dict[str, float] = {}
        self.absent_since: dict[str, float] = {}
        self.deadlines: dict[str, float] = {}
        self.record: dict[str, Any] = {
            "version": PROTOCOL_VERSION,
            "seen": [],
            "active": None,
            "pending": None,
            "last_result": None,
        }
        self.load_error = False
        self.closed = False
        self.workers: set[threading.Thread] = set()
        self._load()

    def _load(self) -> None:
        try:
            self.state.mkdir(mode=PRIVATE_DIRECTORY, exist_ok=True)
            metadata = self.state.lstat()
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) != PRIVATE_DIRECTORY
            ):
                reject("cast_directory_not_private")
            path = self.state / "playback.json"
            if not path.exists():
                self._save()
                return
            value = private_json(path)
            self._validate_record(value)
            self.record = value
            # Restart never replays Open. A dispatched delivery remains available
            # for exact-source settlement after the next explicit status/command.
            pending = self.record["pending"]
            if pending is not None:
                request = request_from_wire(pending["request"])
                self._cancel_pending(request, completion="stopped")
                self._save()
        except (OSError, ValueError, TypeError, KeyError):
            self.load_error = True
            LOG.warning("cast state unavailable; activation disabled")

    @staticmethod
    def _validate_record(value: dict[str, Any]) -> None:
        if (
            set(value) != {"version", "seen", "active", "pending", "last_result"}
            or type(value["version"]) is not int
            or value["version"] != PROTOCOL_VERSION
        ):
            reject("cast_state_invalid")
        seen = value["seen"]
        if (
            not isinstance(seen, list)
            or len(seen) > MAX_SEEN
            or any(
                not isinstance(key, str) or not DIGEST.fullmatch(key) for key in seen
            )
        ):
            reject("cast_state_invalid")
        for kind in ("active", "pending", "last_result"):
            HostBackend._validate_entry(value[kind], kind)

    @staticmethod
    def _validate_entry(row: Any, kind: str) -> None:
        if row is None:
            return
        if not isinstance(row, dict):
            reject("cast_state_invalid")
        request_from_wire(row["request"])
        if kind == "last_result":
            if row.get("phase") not in {"stopped", "ended", "failed", "superseded"}:
                reject("cast_state_invalid")
            return
        lease = row.get("lease")
        if not isinstance(lease, str) or not 0 < len(lease) <= MAX_LEASE:
            reject("cast_state_invalid")
        HostBackend._validate_row(row, kind)

    @staticmethod
    def _validate_row(row: dict[str, Any], kind: str) -> None:
        phase = row.get("phase")
        allowed = (
            {"playing", "stopping"}
            if kind == "active"
            else {"preparing", "opening", "stopping"}
        )
        if phase not in allowed:
            reject("cast_state_invalid")
        if phase in {"opening", "playing", "stopping"}:
            for key in ("file_sha256", "open_sha256"):
                if not isinstance(row.get(key), str) or not DIGEST.fullmatch(row[key]):
                    reject("cast_state_invalid")

    def _save(self) -> None:
        write_private_json(self.state / "playback.json", self.record)

    def _fence(self, request_id: str | None = None) -> None:
        write_private_json(
            self.state / "current-request.json",
            {"request_id": request_id or str(uuid4())},
        )

    def _fence_if(self, request_id: str) -> None:
        path = self.state / "current-request.json"
        if path.exists() and private_json(path).get("request_id") == request_id:
            self._fence()

    def ready(self) -> bool:
        """Readiness remains false until the actual bridge binding is complete."""
        return not self.closed and not self.load_error and self.host.ready()

    def capabilities(self) -> dict[str, Any]:
        """Report required integration capabilities without polling or waking Kodi."""
        return {"protocol": PROTOCOL_VERSION, "ready": self.ready()}

    def _row(self, request: CastRequest) -> tuple[str | None, dict[str, Any] | None]:
        for kind in ("pending", "active"):
            row = self.record[kind]
            if row is not None and row["request"] == asdict(request):
                return kind, row
        return None, None

    def _allow_queue_parent(self, request: CastRequest) -> None:
        if request.parent_request_id is None:
            return
        last = self.record["last_result"]
        if (
            last is None
            or last.get("phase") != "ended"
            or last["request"]["session_id"] != request.session_id
            or last["request"]["request_id"] != request.parent_request_id
        ):
            reject("queue_parent_unproved")

    def start(self, request: CastRequest) -> None:
        """Consume durable intent before dispatch; duplicate requests do not wake."""
        validate_request(request)
        with self.lock:
            if not self.ready():
                reject("backend_not_ready")
            if request.command_id in self.record["seen"]:
                return
            self._allow_queue_parent(request)
            previous = self.record["pending"]
            if previous is not None and previous["phase"] != "preparing":
                old_request = request_from_wire(previous["request"])
                self._cancel_pending(old_request, completion="stopped")
                self._settle(old_request, previous, "pending")
                if self.record["pending"] is not None:
                    # The adapter is durably fenced; the shared coordinator keeps
                    # this exact uncertain delivery for later native settlement.
                    # Local preparation need not wait forever for an absent Open.
                    self._retire_local(old_request, previous, "pending", "failed")
            self.record["seen"] = (self.record["seen"] + [request.command_id])[
                -MAX_SEEN:
            ]
            self._save()
            deadline = time.monotonic() + START_TIMEOUT
            lease = self.host.claim(request, deadline)
            if not isinstance(lease, str) or not lease:
                reject("intent_lease_missing")
            previous = self.record["pending"]
            if previous is not None:
                self._cancel_pending(request_from_wire(previous["request"]))
            self.record["pending"] = {
                "request": asdict(request),
                "lease": lease,
                "phase": "preparing",
            }
            self._save()
            self._fence(request.request_id)
            cancelled = threading.Event()
            self.cancelled[request.request_id] = cancelled
            self.deadlines[request.request_id] = deadline
            self.workers = {worker for worker in self.workers if worker.is_alive()}
            worker = self.launch(lambda: self._run(request, lease, cancelled, deadline))
            if worker is not None:
                self.workers.add(worker)

    def _current(
        self,
        request: CastRequest,
        lease: str,
        cancelled: threading.Event,
        deadline: float,
    ) -> None:
        with self.lock:
            kind, row = self._row(request)
            if (
                cancelled.is_set()
                or kind != "pending"
                or row["lease"] != lease
                or row["phase"] == "stopping"
                or time.monotonic() >= deadline
            ):
                reject("request_cancelled")
        if not self.host.current(request, lease, deadline):
            reject("intent_changed")

    def _run(
        self,
        request: CastRequest,
        lease: str,
        cancelled: threading.Event,
        deadline: float,
    ) -> None:
        try:
            self._current(request, lease, cancelled, deadline)
            target = self.prepare(request, self.state, cancelled, deadline)
            if target.get("file") != manifest_url(request.request_id) or target.get(
                "open_file"
            ) != adapter_url(request.request_id):
                reject("prepared_identity_invalid")
            self._current(request, lease, cancelled, deadline)
            self.host.wake(request, lease, deadline)
            self._current(request, lease, cancelled, deadline)
            with self.lock:
                # Recheck request, lease, cancellation and deadline while holding
                # the same lock that publishes hashes; an older worker cannot
                # modify a replacement row after its last external lease read.
                self._current(request, lease, cancelled, deadline)
                row = self.record["pending"]
                row.update(
                    phase="opening",
                    file_sha256=digest(target["file"]),
                    open_sha256=digest(target["open_file"]),
                )
                self._save()
            self._current(request, lease, cancelled, deadline)
            self.host.mutate(
                request,
                lease,
                None,
                "Player.Open",
                {
                    "item": {"file": target["open_file"]},
                    "options": {
                        "resume": kodi_time(request.start_seconds),
                        "repeat": "off",
                    },
                },
                deadline=deadline,
            )
            with self.lock:
                kind, row = self._row(request)
                if (
                    kind == "pending"
                    and row["lease"] == lease
                    and row["phase"] == "opening"
                    and not cancelled.is_set()
                ):
                    self.deadlines[request.request_id] = min(
                        deadline, time.monotonic() + NATIVE_PROOF_TIMEOUT
                    )
        except Exception as error:  # noqa: BLE001 - sanitize provider/transport failures
            LOG.warning("cast preparation failed type=%s", type(error).__name__)
            with self.lock:
                kind, row = self._row(request)
                if kind == "pending" and row["phase"] != "stopping":
                    self._cancel_pending(request)
                    self._save()

    def _cancel_pending(
        self, request: CastRequest, *, completion: str = "failed"
    ) -> None:
        kind, row = self._row(request)
        if kind != "pending" or row is None:
            return
        event = self.cancelled.pop(request.request_id, None)
        self.deadlines.pop(request.request_id, None)
        self.last_position.pop(request.request_id, None)
        if event is not None:
            event.set()
        if row["phase"] == "preparing":
            self.record["pending"] = None
            self.record["last_result"] = {
                "request": asdict(request),
                "phase": "failed",
            }
        else:
            row.update(phase="stopping", completion=completion)
        # Save the delivery identity before fencing the adapter/preparation.
        self._save()
        self._fence_if(request.request_id)
        self.host.cancel(request, row["lease"])

    def _retire_local(
        self, request: CastRequest, row: dict[str, Any], kind: str, phase: str
    ) -> BackendStatus:
        """Retire receiver bookkeeping, never the shared uncertain delivery proof."""
        if self._row(request) != (kind, row):
            reject("request_cancelled")
        event = self.cancelled.get(request.request_id)
        if event is not None:
            event.set()
        self._fence_if(request.request_id)
        previous = self.record
        self.record = {
            **previous,
            kind: None,
            "last_result": {"request": asdict(request), "phase": phase},
        }
        try:
            self._save()
        except (OSError, ValueError, TypeError, KeyError):
            # Keep the same retryable receiver identity as the durable journal.
            # The adapter fence remains in force even when persistence is down.
            self.record = previous
            raise
        self.cancelled.pop(request.request_id, None)
        self.deadlines.pop(request.request_id, None)
        self.last_position.pop(request.request_id, None)
        self.absent_since.pop(request.request_id, None)
        return BackendStatus(phase)

    def _superseded(
        self, request: CastRequest, row: dict[str, Any], kind: str
    ) -> BackendStatus:
        """Fence only the lost request; a newer admission remains untouched."""
        try:
            result = self._retire_local(request, row, kind, "superseded")
        except (OSError, ValueError, TypeError, KeyError) as error:
            LOG.warning("superseded retirement deferred type=%s", type(error).__name__)
            return BackendStatus("pending")
        try:
            self.host.cancel(request, row["lease"])
        except (OSError, ValueError, TypeError, KeyError) as error:
            LOG.warning("superseded cancellation failed type=%s", type(error).__name__)
        return result

    def _settle(
        self, request: CastRequest, row: dict[str, Any], kind: str
    ) -> BackendStatus:
        try:
            phase = self.host.settle(
                request, row["lease"], time.monotonic() + RPC_TIMEOUT
            )
        except (CastRejected, OSError, ValueError, TypeError, KeyError):
            return BackendStatus("pending")
        if phase == "pending":
            return BackendStatus("pending")
        if phase not in {"stopped", "superseded"}:
            reject("settlement_invalid")
        if self._row(request) != (kind, row):
            reject("request_cancelled")
        self.record[kind] = None
        self._fence_if(request.request_id)
        self.last_position.pop(request.request_id, None)
        self.absent_since.pop(request.request_id, None)
        result = row.get("completion", "stopped") if phase == "stopped" else phase
        self.record["last_result"] = {"request": asdict(request), "phase": result}
        self._save()
        return BackendStatus(result)

    def cancel(self, request: CastRequest) -> None:
        """Fence preparation, retaining and reconciling a possibly opened delivery."""
        validate_request(request)
        with self.lock:
            kind, row = self._row(request)
            if kind == "pending":
                self._cancel_pending(request, completion="stopped")
                if self._row(request)[0] == "pending":
                    self._settle(request, row, kind)

    @staticmethod
    def _seconds(value: dict[str, Any]) -> float:
        value = native_object(value)
        return (
            value.get("hours", 0) * 3600
            + value.get("minutes", 0) * 60
            + value.get("seconds", 0)
            + value.get("milliseconds", 0) / 1000
        )

    def _native(self, request: CastRequest, row: dict[str, Any]) -> NativeProof | None:
        deadline = time.monotonic() + RPC_TIMEOUT
        players = self.host.rpc("Player.GetActivePlayers", {}, deadline)
        if players == []:
            return None
        if not isinstance(players, list) or len(players) != 1:
            reject("native_owner_changed")
        video = players[0]
        if (
            not isinstance(video, dict)
            or type(video.get("playerid")) is not int
            or video["playerid"] != 1
            or video.get("type") != "video"
            or video.get("playertype") != "internal"
        ):
            reject("native_owner_changed")
        player_id = video["playerid"]
        response = self.host.rpc(
            "Player.GetItem", {"playerid": player_id, "properties": ["file"]}, deadline
        )
        item = native_object(native_object(response).get("item"))
        file = item.get("file")
        if not isinstance(file, str):
            reject("native_response_invalid")
        file_hash = digest(file)
        if file_hash not in (row.get("file_sha256"), row.get("open_sha256")):
            if row["phase"] == "opening" and not row.get("matched"):
                return None
            reject("native_owner_changed")
        row["matched"] = True
        props = self.host.rpc(
            "Player.GetProperties",
            {
                "playerid": player_id,
                "properties": [
                    "time",
                    "totaltime",
                    "speed",
                    "currentvideostream",
                    "currentaudiostream",
                ],
            },
            deadline,
        )
        app = self.host.rpc(
            "Application.GetProperties", {"properties": ["volume", "muted"]}, deadline
        )
        if not self.host.current(request, row["lease"], deadline):
            reject("intent_changed")
        props, app = native_object(props), native_object(app)
        position = seconds(self._seconds(props["time"]))
        previous = self.last_position.get(request.request_id, position)
        self.last_position[request.request_id] = position
        video_stream = native_object(props.get("currentvideostream") or {})
        audio_stream = native_object(props.get("currentaudiostream") or {})
        row["player_id"] = player_id
        speed = props.get("speed")
        return NativeProof(
            request.session_id,
            request.request_id,
            request.video_id,
            file_hash,
            PAUSED if speed == 0 else PLAYING,
            position,
            self._seconds(props["totaltime"]),
            speed == 1 and position - previous >= PROGRESS_STEP,
            video_stream.get("width", 0),
            video_stream.get("height", 0),
            video_stream.get("codec", ""),
            audio_stream.get("codec", ""),
            audio_stream.get("channels", 0),
            app.get("volume", 0),
            app.get("muted", True),
        )

    def _absent(
        self, request: CastRequest, row: dict[str, Any], kind: str
    ) -> BackendStatus:
        if kind == "pending":
            return BackendStatus("pending")
        ended = self.host.ended(request, row.get("native_sha256", row["file_sha256"]))
        since = self.absent_since.setdefault(request.request_id, time.monotonic())
        if not ended and time.monotonic() - since < END_EVENT_GRACE:
            return BackendStatus("pending")
        self.absent_since.pop(request.request_id, None)
        phase = "ended" if ended else "stopped"
        self.record["last_result"] = {"request": asdict(request), "phase": phase}
        self.record["active"] = None
        self._fence_if(request.request_id)
        self.last_position.pop(request.request_id, None)
        self._save()
        return BackendStatus(phase)

    def _observe_row(
        self, request: CastRequest, row: dict[str, Any], kind: str
    ) -> BackendStatus:
        if row["phase"] in {"stopping", "preparing"}:
            return (
                self._settle(request, row, kind)
                if row["phase"] == "stopping"
                else BackendStatus("pending")
            )
        if not self.host.current(request, row["lease"], time.monotonic() + RPC_TIMEOUT):
            return self._superseded(request, row, kind)
        if kind == "pending" and time.monotonic() >= self.deadlines.get(
            request.request_id, 0
        ):
            self._cancel_pending(request)
            return (
                self._settle(request, row, kind)
                if self._row(request)[0] == "pending"
                else BackendStatus("failed")
            )
        with self.read_lock:
            proof = self._native(request, row)
        if proof is None:
            return self._absent(request, row, kind)
        self.absent_since.pop(request.request_id, None)
        media = (
            proof.width > 0
            and proof.height >= MIN_HEIGHT
            and proof.video_codec
            and proof.audio_codec
            and proof.audio_channels > 0
        )
        if not media or (kind == "pending" and not proof.progressing):
            return BackendStatus("pending")
        if kind == "pending":
            self._promote_observed(request, row, proof.file_sha256)
        phase = "paused" if proof.state == PAUSED else "playing"
        return BackendStatus(phase, proof)

    def _promote_observed(
        self, request: CastRequest, row: dict[str, Any], native_sha256: str
    ) -> None:
        """Promote a proven pending delivery and retire only its prior bookkeeping."""
        prior = self.record["active"]
        if prior is not None:
            self.last_position.pop(prior["request"]["request_id"], None)
        self.cancelled.pop(request.request_id, None)
        self.deadlines.pop(request.request_id, None)
        self.record["active"], self.record["pending"] = row, None
        row["phase"] = "playing"
        row["native_sha256"] = native_sha256
        self._save()

    def observe(self, request: CastRequest) -> BackendStatus:
        """Return native identity, audio/video and clock proof for this request."""
        validate_request(request)
        with self.lock:
            kind, row = self._row(request)
            if row is None:
                last = self.record["last_result"]
                phase = (
                    last["phase"]
                    if last and last["request"] == asdict(request)
                    else "stopped"
                )
                return BackendStatus(phase)
            try:
                return self._observe_row(request, row, kind)
            except CastRejected as error:
                if str(error) in {
                    "intent_changed",
                    "power_intent_changed",
                    "power_not_ready",
                    "native_owner_changed",
                }:
                    return self._superseded(request, row, kind)
                return BackendStatus("pending")
            except (OSError, ValueError, TypeError, KeyError):
                return BackendStatus("pending")

    def _control_calls(
        self, action: str, value: Any, player_id: int, duration: float
    ) -> list[tuple[str, dict[str, Any]]]:
        if action in {"pause", "resume"} and value is None:
            return [
                (
                    "Player.PlayPause",
                    {"playerid": player_id, "play": action == "resume"},
                )
            ]
        if action == "stop" and value is None:
            return [("Player.Stop", {"playerid": player_id})]
        if action == "seek":
            position = seconds(value)
            if position > duration:
                reject("invalid_position")
            return [
                (
                    "Player.Seek",
                    {"playerid": player_id, "value": {"time": kodi_time(position)}},
                )
            ]
        if (
            action == "volume"
            and isinstance(value, (tuple, list))
            and len(value) == VOLUME_FIELDS
            and type(value[0]) is int
            and 0 <= value[0] <= MAX_VOLUME
            and type(value[1]) is bool
        ):
            return [
                ("Application.SetVolume", {"volume": value[0]}),
                ("Application.SetMute", {"mute": value[1]}),
            ]
        return reject("invalid_control")

    def control(
        self, request: CastRequest, expected_file_sha256: str, action: str, value: Any
    ) -> None:
        """Require established ownership, including paused sessions, before controls."""
        with self.lock:
            kind, row = self._row(request)
            observed = self.observe(request)
            proof = observed.proof
            if (
                kind != "active"
                or row is None
                or proof is None
                or observed.phase not in {"playing", "paused"}
                or proof.file_sha256 != expected_file_sha256
            ):
                reject("native_owner_changed")
            calls = self._control_calls(action, value, row["player_id"], proof.duration)
            if action == "stop":
                row.update(phase="stopping", completion="stopped")
                self._save()
                self.host.cancel(request, row["lease"])
                self._settle(request, row, kind)
                return
            for method, params in calls:
                self.host.mutate(
                    request,
                    row["lease"],
                    expected_file_sha256,
                    method,
                    params,
                    deadline=time.monotonic() + RPC_TIMEOUT,
                )

    def close(self) -> None:
        """Fence and reap pending preparation without stopping active media."""
        with self.lock:
            self.closed = True
            pending = self.record["pending"]
            if pending is not None:
                self._cancel_pending(request_from_wire(pending["request"]))
                self._save()
            workers = tuple(self.workers)
        deadline = time.monotonic() + RPC_TIMEOUT
        for worker in workers:
            worker.join(timeout=max(0.0, deadline - time.monotonic()))

    def dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Expose one strict action schema to the existing authenticated bridge."""
        action = payload.get("action")
        expected = {"action", "request"}
        if action == "control":
            expected |= {"expected_file_sha256", "control", "value"}
        if set(payload) != expected or action not in {
            "start",
            "cancel",
            "status",
            "control",
        }:
            reject("invalid_cast_action")
        request = request_from_wire(payload["request"])
        if action == "start":
            self.start(request)
        elif action == "cancel":
            self.cancel(request)
        elif action == "control":
            self.control(
                request,
                payload["expected_file_sha256"],
                payload["control"],
                payload["value"],
            )
        observed = (
            self.observe(request) if action == "status" else BackendStatus("pending")
        )
        return {
            "protocol": PROTOCOL_VERSION,
            "phase": observed.phase,
            "proof": asdict(observed.proof) if observed.proof else None,
        }


class NoRedirect(HTTPRedirectHandler):
    """Never forward a private host token to another location."""

    def redirect_request(
        self,
        _req: Any,
        _fp: Any,
        _code: int,
        _msg: str,
        _headers: Any,
        _newurl: str,
    ) -> None:
        """Refuse every redirect rather than interpreting a new control origin."""
        reject("bridge_redirect_refused")


class BridgeBackend:
    """Use only the fixed authenticated host listener from the receiver."""

    def __init__(self, config: dict[str, Any]) -> None:
        """Read the explicitly configured existing token without logging it."""
        if config.get("bridge_url", BRIDGE_ORIGIN) != BRIDGE_ORIGIN:
            reject("bridge_origin_invalid")
        self.base = BRIDGE_ORIGIN
        path = Path.home() / ".config/ha-host-actions/token"
        metadata = path.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) != PRIVATE_FILE
        ):
            reject("bridge_token_not_private")
        with path.open("r") as stream:
            self.token = stream.read(MAX_TOKEN_BYTES + 1).strip()
        if (
            not self.token
            or len(self.token) > MAX_TOKEN_BYTES
            or any(ch in self.token for ch in "\r\n")
        ):
            reject("bridge_token_invalid")
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def _call(
        self, route: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data = json.dumps(payload).encode() if payload is not None else None
        request = Request(  # noqa: S310 - fixed host bridge origin; redirects refused
            self.base + route,
            data=data,
            headers={"Content-Type": "application/json", "X-HA-Host-Token": self.token},
        )
        try:
            with self.opener.open(request, timeout=RPC_TIMEOUT) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            if self._guard_rejection(error):
                reject("cast_command_rejected")
            raise
        if len(raw) > MAX_RESPONSE_BYTES:
            reject("bridge_response_oversize")
        value = json.loads(raw)
        if (
            not isinstance(value, dict)
            or value.get("ok") is not True
            or value.get("protocol") != PROTOCOL_VERSION
        ):
            reject("bridge_response_invalid")
        return value

    @staticmethod
    def _guard_rejection(error: HTTPError) -> bool:
        if error.code != CONFLICT_STATUS:
            return False
        try:
            raw = error.read(MAX_RESPONSE_BYTES + 1)
            value = json.loads(raw)
            return (
                len(raw) <= MAX_RESPONSE_BYTES
                and isinstance(value, dict)
                and value.get("protocol") == PROTOCOL_VERSION
                and value.get("ok") is False
                and isinstance(value.get("error"), str)
            )
        except (OSError, ValueError):
            return False

    def ready(self) -> bool:
        """Missing routes or incomplete binding prevent all receiver activation."""
        try:
            return self._call("/kodi/cast/capabilities").get("ready") is True
        except (OSError, ValueError, HTTPError, URLError):
            return False

    def _action(
        self, request: CastRequest, action: str, **extra: Any
    ) -> dict[str, Any]:
        validate_request(request)
        return self._call(
            "/kodi/cast", {"action": action, "request": asdict(request), **extra}
        )

    def start(self, request: CastRequest) -> None:
        """Submit an attributed fresh play; server durably deduplicates it."""
        self._action(request, "start")

    def cancel(self, request: CastRequest) -> None:
        """Fence only this pending request at the server."""
        self._action(request, "cancel")

    def observe(self, request: CastRequest) -> BackendStatus:
        """Parse a correlated native receipt rather than treating a 200 as playback."""
        try:
            value = self._action(request, "status")
        except (OSError, HTTPError, URLError):
            return BackendStatus("pending")
        phase = value.get("phase")
        if phase not in {
            "pending",
            "playing",
            "paused",
            "stopped",
            "ended",
            "failed",
            "superseded",
        }:
            reject("bridge_phase_invalid")
        proof = (
            NativeProof(**value["proof"]) if value.get("proof") is not None else None
        )
        return BackendStatus(phase, proof)

    def control(
        self, request: CastRequest, expected_file_sha256: str, action: str, value: Any
    ) -> None:
        """Require the server to repeat the immediate identity and intent check."""
        self._action(
            request,
            "control",
            expected_file_sha256=expected_file_sha256,
            control=action,
            value=value,
        )


def create_backend(config: dict[str, Any]) -> BridgeBackend:
    """Bind the existing receiver entry point to the real bridge protocol."""
    return BridgeBackend(config)
