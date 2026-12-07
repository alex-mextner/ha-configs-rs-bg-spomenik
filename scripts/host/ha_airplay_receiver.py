#!/usr/bin/env python3
# Copyright (C) 2026 alex-mextner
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
_MEDIA_PATH = re.compile(r"/airplay/([0-9a-f]{16})\.(ts|flv|m3u)")
_TS_SIZE = 188
_TS_SYNC = 0x47
_FLV_HEADER_BYTES = 13
_FLV_TAG_HEADER_BYTES = 11
_FLV_VIDEO_BODY_BYTES = 5
_FLV_AUDIO_BODY_BYTES = 2
_FLV_AUDIO_CONFIG_MIN = 4
_FLV_AUDIO_TAG = 8
_FLV_SCRIPT_TAG = 18
_FLV_AVC_CODEC = 7
_FLV_AAC_CODEC = 10
_AVC_CONFIG_MIN = 7
_AVC_IDR_NAL = 5
_NATIVE_MEDIA_MIN = 9
_TS_NULL_PACKET = bytes.fromhex("471fff10") + b"\xff" * 184
_PSI_MIN_SECTION = 12
_PMT_MIN_SECTION = 16
_H264_STREAM_TYPE = 0x1B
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
_MAX_STOP_ATTEMPTS = 4
_STOP_DELAYS = (1.0, 2.0, 4.0)
_STOP_RECHECK_SECONDS = 60.0
_STOP_RECHECK_SPACING = 5.0
_MAX_PENDING_STOPS = 128
_HOST_TIMEOUT = 4.0
_SHUTDOWN_SECONDS = 4.0
_HTTP_TIMEOUT = 8.0
_HTTP_HANDLERS = 8
_HOST_TERMINAL = frozenset({"cancelled", "failed", "stopped", "superseded"})
_HOST_STATUSES = _HOST_TERMINAL | {"accepted", "pending", "playing"}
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


def _transport_payload(packet: bytes) -> tuple[bytes, bool]:
    """Locate clear TS payload and its random-access indication."""
    control = (packet[3] >> 4) & 3
    if not control & 1 or packet[3] & 0xC0:
        return b"", False
    offset = 4
    random_access = False
    if control & 2:
        offset += 1 + packet[4]
        random_access = packet[4] > 0 and bool(packet[5] & 0x40)
    if offset >= _TS_SIZE:
        return b"", False
    return packet[offset:], random_access


def _mpeg_crc(data: bytes) -> int:
    """Verify the MPEG-2 PSI CRC before retaining a decoder's program tables."""
    crc = 0xFFFFFFFF
    for value in data:
        crc ^= value << 24
        for _ in range(8):
            crc = ((crc << 1) ^ (0x04C11DB7 if crc & 0x80000000 else 0)) & 0xFFFFFFFF
    return crc


def _program_section(payload: bytes, table: int) -> bytes:
    """Accept one complete current table from the pinned single-program mux."""
    if not payload:
        return b""
    section = payload[1 + payload[0] :]
    if len(section) < _PSI_MIN_SECTION or section[0] != table or not section[1] & 0x80:
        return b""
    length = 3 + ((section[1] & 15) << 8 | section[2])
    if length > len(section) or length < _PSI_MIN_SECTION or not section[5] & 1:
        return b""
    section = section[:length]
    return b"" if _mpeg_crc(section) else section


class TransportIndex:
    """Retain bounded PAT/PMT headers and only actual video random-access positions."""

    def __init__(self) -> None:
        """Start with no usable join until a complete program and H264 RAP arrive."""
        self.pat = b""
        self.pmt = b""
        self.pmt_pid: int | None = None
        self.video_pid: int | None = None
        self.points: deque[tuple[int, int, bytes]] = deque(maxlen=128)

    def _pat(self, packet: bytes, payload: bytes) -> None:
        section = _program_section(payload, 0)
        if (len(section) - _PSI_MIN_SECTION) % 4:
            return
        for offset in range(8, len(section) - 4, 4):
            if section[offset : offset + 2] == b"\x00\x00":
                continue
            pid = ((section[offset + 2] & 31) << 8) | section[offset + 3]
            if pid != self.pmt_pid:
                self.pmt, self.video_pid = b"", None
                self.points.clear()
            self.pat, self.pmt_pid = packet, pid
            return

    def _pmt(self, packet: bytes, payload: bytes) -> None:
        section = _program_section(payload, 2)
        if len(section) < _PMT_MIN_SECTION:
            return
        offset = 12 + ((section[10] & 15) << 8 | section[11])
        while offset + 5 <= len(section) - 4:
            size = 5 + ((section[offset + 3] & 15) << 8 | section[offset + 4])
            if offset + size > len(section) - 4:
                return
            if section[offset] == _H264_STREAM_TYPE:
                pid = ((section[offset + 1] & 31) << 8) | section[offset + 2]
                if pid != self.video_pid:
                    self.points.clear()
                self.pmt, self.video_pid = packet, pid
                return
            offset += size

    def append(self, sequence: int, data: bytes) -> None:
        """Index payload starts; delta packets never become join points."""
        for offset in range(0, len(data), _TS_SIZE):
            packet = data[offset : offset + _TS_SIZE]
            if not packet[1] & 0x40:
                continue
            pid = ((packet[1] & 31) << 8) | packet[2]
            payload, random_access = _transport_payload(packet)
            if pid == 0:
                self._pat(packet, payload)
            elif pid == self.pmt_pid:
                self._pmt(packet, payload)
            elif pid == self.video_pid and random_access and self.pat and self.pmt:
                self.points.append((sequence, offset, self.pat + self.pmt))

    def prune(self, first_sequence: int) -> None:
        """Discard join positions whose media has been evicted."""
        while self.points and self.points[0][0] < first_sequence:
            self.points.popleft()


def _flv_tag(kind: int, timestamp: int, body: bytes) -> bytes:
    """Frame one complete FLV tag without changing source media bytes."""
    header = (
        bytes([kind])
        + len(body).to_bytes(3, "big")
        + (timestamp & 0xFFFFFF).to_bytes(3, "big")
        + bytes([(timestamp >> 24) & 0xFF])
        + b"\0\0\0"
    )
    return header + body + (len(body) + 11).to_bytes(4, "big")


def _flv_clock(elapsed_ms: int, source_timestamp_ms: int) -> bytes:
    """Publish actual receiver clock observations as a separate AMF data track."""
    event = b"onReceiverClock"
    body = b"\x02" + len(event).to_bytes(2, "big") + event + b"\x08\0\0\0\x02"
    for name, value in (
        (b"receiverElapsedMillis", elapsed_ms),
        (b"lastSourceTimestampMillis", source_timestamp_ms),
    ):
        body += len(name).to_bytes(2, "big") + name + b"\0" + struct.pack(">d", value)
    return _flv_tag(18, elapsed_ms, body + b"\0\0\x09")


class FlvParser:
    """Reassemble bounded native fragments into complete header/tag records."""

    def __init__(self, limit: int) -> None:
        """Bound partial records by the configured per-session memory budget."""
        self.limit = limit
        self.pending = bytearray()
        self.header_seen = False

    def feed(self, payload: bytes) -> list[bytes]:
        """Publish only whole records; HTTP metadata cannot split a media tag."""
        if len(self.pending) + len(payload) > self.limit:
            message = "FLV record exceeds the session bound"
            raise _error(message)
        self.pending.extend(payload)
        records = []
        if not self.header_seen:
            if len(self.pending) < _FLV_HEADER_BYTES:
                return records
            raw = bytes(self.pending[:13])
            if (
                raw[:4] != b"FLV\x01"
                or raw[4] & ~5
                or raw[5:9] != b"\0\0\0\x09"
                or raw[9:] != b"\0\0\0\0"
            ):
                message = "Unsupported FLV header"
                raise _error(message)
            records.append(raw)
            del self.pending[:13]
            self.header_seen = True
        while len(self.pending) >= _FLV_TAG_HEADER_BYTES:
            size = int.from_bytes(self.pending[1:4], "big") + 15
            if (
                self.pending[0] not in {8, 9, 18}
                or self.pending[8:11] != b"\0\0\0"
                or size > self.limit
            ):
                message = "Unsupported FLV tag"
                raise _error(message)
            if len(self.pending) < size:
                break
            record = bytes(self.pending[:size])
            if int.from_bytes(record[-4:], "big") != size - 4:
                message = "Inconsistent FLV tag length"
                raise _error(message)
            records.append(record)
            del self.pending[:size]
        return records


def _avc_parameter_sets(config: bytes, offset: int, count: int, nal_type: int) -> int:
    """Validate bounded AVC parameter sets from the native parser."""
    if count == 0:
        message = "Missing AVC parameter sets"
        raise _error(message)
    for _ in range(count):
        if offset + 2 > len(config):
            message = "Incomplete AVC parameter set"
            raise _error(message)
        size = int.from_bytes(config[offset : offset + 2], "big")
        offset += 2
        if not size or offset + size > len(config) or config[offset] & 31 != nal_type:
            message = "Invalid AVC parameter set"
            raise _error(message)
        offset += size
    return offset


def _avc_length_size(config: bytes) -> int:
    """Require AVC configuration before indexing a keyframe tag."""
    if not _AVC_CONFIG_MIN <= len(config) <= _MAX_CONFIG_BYTES or config[0] != 1:
        message = "Unsupported AVC configuration"
        raise _error(message)
    length_size = (config[4] & 3) + 1
    if length_size not in {1, 2, 4}:
        message = "Unsupported AVC NAL length"
        raise _error(message)
    offset = _avc_parameter_sets(config, 6, config[5] & 31, 7)
    if offset >= len(config):
        message = "Missing AVC picture parameter sets"
        raise _error(message)
    _avc_parameter_sets(config, offset + 1, config[offset], 8)
    return length_size


def _avc_has_idr(payload: bytes, length_size: int) -> bool:
    """Validate complete NAL records and distinguish the source IDR."""
    offset, found = 0, False
    while offset < len(payload):
        if offset + length_size > len(payload):
            message = "Incomplete AVC access unit"
            raise _error(message)
        size = int.from_bytes(payload[offset : offset + length_size], "big")
        offset += length_size
        if not size or offset + size > len(payload):
            message = "Invalid AVC access unit"
            raise _error(message)
        found |= payload[offset] & 31 == _AVC_IDR_NAL
        offset += size
    return found


class FlvIndex:
    """Retain codec headers and complete original keyframe join positions."""

    def __init__(self) -> None:
        """Start with no codec authority and no admitted random-access point."""
        self.header = b""
        self.video_config = b""
        self.audio_config = b""
        self.metadata = b""
        self.length_size = 0
        self.last_timestamp_ms = 0
        self.points: deque[tuple[int, int, bytes]] = deque()

    def append(self, sequence: int, record: bytes) -> None:
        """Index complete source records without manufacturing media frames."""
        if record.startswith(b"FLV"):
            self.header = record
            return
        kind, body = record[0], record[11:-4]
        if kind == _FLV_SCRIPT_TAG:
            if len(record) <= _MAX_CONFIG_BYTES:
                self.metadata = record
            return
        self.last_timestamp_ms = int.from_bytes(record[4:7], "big") | record[7] << 24
        if kind == _FLV_AUDIO_TAG:
            self._audio(record, body)
        else:
            self._video(sequence, record, body)

    def _audio(self, record: bytes, body: bytes) -> None:
        if (
            len(body) < _FLV_AUDIO_BODY_BYTES
            or body[0] >> 4 != _FLV_AAC_CODEC
            or body[1] not in {0, 1}
        ):
            message = "Unsupported FLV audio"
            raise _error(message)
        if body[1] == 0:
            if not _FLV_AUDIO_CONFIG_MIN <= len(body) <= _MAX_CONFIG_BYTES:
                message = "Unsupported AAC configuration"
                raise _error(message)
            self.audio_config = record

    def _video(self, sequence: int, record: bytes, body: bytes) -> None:
        if (
            len(body) < _FLV_VIDEO_BODY_BYTES
            or body[0] & 15 != _FLV_AVC_CODEC
            or body[1] not in {0, 1, 2}
        ):
            message = "Unsupported FLV video"
            raise _error(message)
        if body[1] == 0:
            self.length_size = _avc_length_size(body[5:])
            self.video_config = record
        elif body[1] == 1 and self.length_size:
            is_idr = _avc_has_idr(body[5:], self.length_size)
            if body[0] >> 4 == 1 and is_idr and self.header:
                prefix = (
                    self.header + self.metadata + self.video_config + self.audio_config
                )
                # Joins use only the newest retained IDR. Keep one snapshot so
                # small IDRs cannot multiply the separately bounded codec prefix.
                self.points.clear()
                self.points.append((sequence, 0, prefix))

    def prune(self, first_sequence: int) -> None:
        """Forget keyframes whose complete source record has been evicted."""
        while self.points and self.points[0][0] < first_sequence:
            self.points.popleft()


class StreamSession:
    """Keep a bounded TS buffer and an atomic cancellation/dispatch boundary."""

    def __init__(
        self,
        nonce: str,
        pid: int,
        limit: int,
        *,
        await_subscriber: bool = False,
        container: str = "mpegts",
    ) -> None:
        """Initialize the owned lifecycle state and its bounded resources."""
        self.nonce, self.pid, self.limit = nonce, pid, limit
        self.container = container
        self.created = time.monotonic()
        self.parser = FlvParser(limit) if container == "flv" else None
        self.condition = threading.Condition()
        self.chunks: deque[tuple[int, bytes]] = deque()
        self.index = FlvIndex() if container == "flv" else TransportIndex()
        self.size = 0
        self.sequence = 0
        self.bootstrap_end = 0
        self.closed = False
        self.finished = False
        self.requested = False
        self.dispatched = False
        self.subscribed = False
        self.await_subscriber = await_subscriber
        self.failures = 0
        self.last_host_outcome: tuple[bool, str] | None = None

    @property
    def extension(self) -> str:
        """Keep the admitted format immutable for all endpoint and owner checks."""
        return "flv" if self.container == "flv" else "ts"

    @property
    def mime_type(self) -> str:
        """Declare the immutable session container to the stock player."""
        return "video/x-flv" if self.container == "flv" else "video/mp2t"

    def _append_record(self, payload: bytes) -> None:
        self.index.append(self.sequence, payload)
        if self.parser and not self.bootstrap_end and self.index.points:
            self.bootstrap_end = self.sequence + 1
        self.chunks.append((self.sequence, payload))
        self.sequence += 1
        self.size += len(payload)

    def _trim(self) -> None:
        partial = len(self.parser.pending) if self.parser else 0
        while self.size + partial > self.limit and self.chunks:
            self.size -= len(self.chunks.popleft()[1])
        had_join = bool(self.index.points)
        self.index.prune(self.chunks[0][0] if self.chunks else self.sequence)
        if had_join and not self.index.points:
            _LOG.warning("stage=stream_keyframe_evicted buffered_bytes=%d", self.size)

    def append(self, payload: bytes) -> bool:
        """Dispatch FLV once its complete original keyframe and headers exist."""
        with self.condition:
            if self.closed or self.finished:
                return False
            records = self.parser.feed(payload) if self.parser else [payload]
            for record in records:
                self._append_record(record)
            self._trim()
            ready = bool(self.index.points) if self.parser else bool(records)
            first = not self.requested and ready
            self.requested |= ready
            self.condition.notify_all()
            return first

    def clock_tag(self) -> bytes:
        """Observe the receiver clock without changing buffered media or its PTS."""
        with self.condition:
            if not isinstance(self.index, FlvIndex):
                return _TS_NULL_PACKET
            elapsed_ms = max(0, int((time.monotonic() - self.created) * 1000))
            return _flv_clock(elapsed_ms, self.index.last_timestamp_ms)

    def begin_dispatch(self) -> bool:
        """Exclude a cancelled stream before the host receives any start request."""
        with self.condition:
            if self.closed:
                return False
            self.dispatched = True
            return True

    def finish(self) -> None:
        """Keep final transport bytes readable until their consumer reaches EOF."""
        with self.condition:
            self.finished = True
            self.condition.notify_all()

    def close(self) -> bool:
        """Release all media immediately and report whether a host stop is necessary."""
        with self.condition:
            needs_stop = self.dispatched and not self.closed
            self.closed = True
            self.chunks.clear()
            self.index = FlvIndex() if self.container == "flv" else TransportIndex()
            if self.parser:
                self.parser.pending.clear()
            self.size = 0
            self.condition.notify_all()
            return needs_stop

    def cursor(self) -> tuple[int, bytes] | None:
        """Join the newest retained decodable GOP, waiting briefly if it was evicted."""
        with self.condition:
            self.condition.wait_for(lambda: self.closed or self.index.points, timeout=4)
            if self.closed or not self.index.points or not self.chunks:
                _LOG.warning(
                    "stage=stream_join_unavailable reason=%s buffered_bytes=%d",
                    "closed" if self.closed else "missing_random_access",
                    self.size,
                )
                return None
            if self.await_subscriber and not self.subscribed:
                return self._initial_cursor()
            sequence, offset, headers = self.index.points[-1]
            _, payload = self.chunks[sequence - self.chunks[0][0]]
            return sequence + 1, headers + payload[offset:]

    def _initial_cursor(self) -> tuple[int, bytes] | None:
        sequence, payload = self.chunks[0]
        if sequence:
            _LOG.warning("stage=stream_join_unavailable reason=prefix_evicted")
            return None
        if not self.parser:
            return sequence + 1, payload
        # The acknowledgement follows one successful write of the complete
        # original prefix, including leading audio and the first full IDR.
        # A header-only failed write leaves this same bootstrap available.
        return self.bootstrap_end, b"".join(
            data for number, data in self.chunks if number < self.bootstrap_end
        )

    def read(self, cursor: int) -> tuple[int, bytes] | None:
        """Disconnect a lagging client before transport packets are skipped."""
        with self.condition:
            self.condition.wait_for(
                lambda: self.closed or self.finished or self.sequence > cursor,
                timeout=0.1 if self.container == "flv" else 4,
            )
            if self.closed or (self.finished and cursor >= self.sequence):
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


@dataclass
class StopRequest:
    """Keep a cancellation attempt pending until its exact nonce is acknowledged."""

    session: StreamSession
    attempts: int = 0
    due: float = 0.0
    exhausted: bool = False


class HostActions:
    """Serialize host operations without allowing failed cancellation to spin."""

    def __init__(self, relay: AirPlayRelay, config: ReceiverConfig) -> None:
        """Initialize bounded cancellation records and the one action worker."""
        self.relay, self.config = relay, config
        self.condition = threading.Condition()
        self.pending_start: StreamSession | None = None
        self.pending_control: tuple[str, StreamSession] | None = None
        self.pending_stops: OrderedDict[str, StopRequest] = OrderedDict()
        self.closing = False
        self.close_deadline = 0.0
        self.after_stop = False
        self.next_stop_recheck = 0.0
        self.next_poll = time.monotonic() + _POLL_SECONDS
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        self.thread = threading.Thread(
            target=self._run, name="airplay-host-actions", daemon=True
        )
        self.thread.start()

    def submit(self, operation: str, session: StreamSession) -> None:
        """Coalesce controls, preserving a stop's attempts and uncertainty."""
        with self.condition:
            if operation == "start":
                self.pending_start = session
            elif operation == "stop":
                self._cancel_pending(session)
                if session.dispatched:
                    self.pending_stops.setdefault(session.nonce, StopRequest(session))
            else:
                self.pending_control = operation, session
            self.condition.notify_all()

    def _cancel_pending(self, session: StreamSession) -> None:
        if self.pending_start is session:
            self.pending_start = None
        if self.pending_control and self.pending_control[1] is session:
            self.pending_control = None

    def _pending_control(self) -> tuple[str, StreamSession] | None:
        if self.pending_start is not None:
            session, self.pending_start = self.pending_start, None
            return "start", session
        if self.pending_control is not None:
            control, self.pending_control = self.pending_control, None
            return control
        return None

    def _pending_action(self) -> tuple[str, StreamSession] | None:
        if self.after_stop:
            self.after_stop = False
            control = self._pending_control()
            if control is not None:
                return control
        now = time.monotonic()
        pending = next(
            (
                item
                for item in self.pending_stops.values()
                if self._stop_due(item) <= now
            ),
            None,
        )
        if pending is None:
            return self._pending_control()
        if pending.exhausted:
            self.next_stop_recheck = now + _STOP_RECHECK_SPACING
            self.pending_stops.move_to_end(pending.session.nonce)
        pending.attempts += 1
        pending.due = float("inf")
        self.after_stop = True
        return "stop", pending.session

    def _stop_due(self, pending: StopRequest) -> float:
        if not pending.exhausted:
            return pending.due
        if self.closing:
            return float("inf")
        return max(pending.due, self.next_stop_recheck)

    def _wait_delay(self, active: StreamSession | None, now: float) -> float | None:
        due = [self._stop_due(pending) for pending in self.pending_stops.values()]
        if self.closing:
            due.append(self.close_deadline)
        elif active is not None:
            due.append(self.next_poll)
        return max(0.01, min(due) - now) if due else None

    def _shutdown_complete(self, now: float) -> bool:
        return self.closing and (
            now >= self.close_deadline
            or all(pending.exhausted for pending in self.pending_stops.values())
        )

    def _next(self) -> tuple[str, StreamSession] | None:
        with self.condition:
            while True:
                now = time.monotonic()
                if self._shutdown_complete(now):
                    return None
                ready = self._pending_action()
                if ready is not None:
                    return ready
                active = None if self.closing else self.relay.active_dispatched()
                if active is not None and self.next_poll <= now:
                    self.next_poll = now + _POLL_SECONDS
                    return "status", active
                self.condition.wait(timeout=self._wait_delay(active, now))

    def _request(self, operation: str, session: StreamSession) -> dict[str, object]:
        body = {"operation": operation, "session_id": session.nonce}
        if operation == "start":
            body["url"] = self.relay.stream_url(session.nonce, session.container)
        request = urllib.request.Request(  # noqa: S310 - validated local HTTP endpoint
            self.config.host_url,
            data=json.dumps(body).encode(),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-HA-Host-Token": self.config.token,
            },
        )
        timeout = _HOST_TIMEOUT
        with self.condition:
            if self.closing:
                timeout = min(timeout, max(0.1, self.close_deadline - time.monotonic()))
        with self.opener.open(request, timeout=timeout) as response:
            value = json.loads(response.read(65537))
        if (
            not isinstance(value, dict)
            or value.get("session_id") != session.nonce
            or not isinstance(value.get("ok"), bool)
            or not isinstance(value.get("status"), str)
            or value["status"] not in _HOST_STATUSES
        ):
            message = "Host response did not provide a valid matching session outcome"
            raise _error(message)
        return value

    def _stop_outcome(self, session: StreamSession, *, acknowledged: bool) -> None:
        with self.condition:
            pending = self.pending_stops.get(session.nonce)
            if pending is None:
                return
            if acknowledged:
                del self.pending_stops[session.nonce]
                _LOG.info(
                    "stage=host_revocation_acknowledged attempts=%d", pending.attempts
                )
            elif pending.attempts >= _MAX_STOP_ATTEMPTS:
                pending.exhausted = True
                pending.due = time.monotonic() + _STOP_RECHECK_SECONDS
                _LOG.warning(
                    "stage=host_stop_unconfirmed attempts=%d", pending.attempts
                )
            else:
                pending.due = time.monotonic() + _STOP_DELAYS[pending.attempts - 1]
                _LOG.warning("stage=host_stop_retry attempts=%d", pending.attempts)
            self.condition.notify_all()

    def _may_dispatch(self, operation: str, session: StreamSession) -> bool:
        if operation == "start":
            with self.condition:
                full = len(self.pending_stops) >= _MAX_PENDING_STOPS
                allowed = (
                    not full
                    and not self.closing
                    and self.relay.owns(session)
                    and session.begin_dispatch()
                )
            if full:
                _LOG.warning("stage=host_stop_capacity_exhausted")
                self.relay.revoke(session)
            return allowed
        return operation == "stop" or self.relay.owns(session)

    def _failed(self, operation: str, session: StreamSession, error: Exception) -> None:
        _LOG.warning(
            "AirPlay host action %s failed: %s", operation, type(error).__name__
        )
        if operation == "stop":
            self._stop_outcome(session, acknowledged=False)
            return
        session.failures += 1
        if operation == "start" or session.failures >= _MAX_HOST_FAILURES:
            self.relay.revoke(session)

    def _execute(self, operation: str, session: StreamSession) -> None:
        if not self._may_dispatch(operation, session):
            return
        try:
            result = self._request(operation, session)
            outcome = (bool(result["ok"]), str(result["status"]))
            if operation != "status" or session.last_host_outcome != outcome:
                _LOG.info(
                    "stage=host_outcome operation=%s status=%s ok=%s",
                    operation,
                    result["status"],
                    result["ok"],
                )
            session.last_host_outcome = outcome
            if operation == "stop":
                self._stop_outcome(
                    session,
                    acknowledged=result["ok"] is True
                    and result["status"] in _HOST_TERMINAL,
                )
                return
            session.failures = 0
            if result["ok"] is not True or result["status"] in _HOST_TERMINAL:
                _LOG.info(
                    "stage=host_revoked status=%s ok=%s", result["status"], result["ok"]
                )
                self.relay.revoke(session)
        except Exception as error:  # noqa: BLE001 - one malformed local response must not kill the worker.
            self._failed(operation, session, error)

    def _run(self) -> None:
        while True:
            action = self._next()
            if action is None:
                return
            try:
                self._execute(*action)
            except Exception as error:  # noqa: BLE001 - preserve the action worker after a local runtime failure.
                _LOG.warning(
                    "stage=host_action_runtime_failure error_class=%s",
                    type(error).__name__,
                )
                self._failed(*action, error)

    def diagnostics(self) -> dict[str, int]:
        """Report cancellation uncertainty without publishing stream capabilities."""
        with self.condition:
            unconfirmed = sum(
                pending.exhausted for pending in self.pending_stops.values()
            )
            return {
                "host_stop_pending": len(self.pending_stops) - unconfirmed,
                "host_stop_unconfirmed": unconfirmed,
            }

    def close(self) -> None:
        """Bound shutdown; elapsed time never proves that a host stop succeeded."""
        with self.condition:
            self.closing = True
            self.close_deadline = time.monotonic() + _SHUTDOWN_SECONDS
            self.pending_start = None
            self.pending_control = None
            self.condition.notify_all()
        self.thread.join(timeout=_SHUTDOWN_SECONDS + 1)
        outcome = self.diagnostics()
        if outcome["host_stop_pending"] or outcome["host_stop_unconfirmed"]:
            _LOG.warning(
                "stage=shutdown_with_unconfirmed_stops pending=%d exhausted=%d",
                outcome["host_stop_pending"],
                outcome["host_stop_unconfirmed"],
            )


class AirPlayRelay:
    """Associate native events and stream bytes with one revocable media owner."""

    def __init__(
        self, config: ReceiverConfig, terminate_child: Callable[[int], None]
    ) -> None:
        """Initialize the owned lifecycle state and its bounded resources."""
        self.config, self.terminate_child = config, terminate_child
        self.lock = threading.RLock()
        self.active: StreamSession | None = None
        self.subscribe_callback: Callable[[StreamSession], bool] | None = None
        self.retired: OrderedDict[str, float] = OrderedDict()
        self.actions = HostActions(self, config)

    def stream_url(self, nonce: str, container: str = "mpegts") -> str:
        """Use the captured session format, never a newer active owner's format."""
        extension = "flv" if container == "flv" else "ts"
        return f"http://127.0.0.1:{self.config.http_port}/airplay/{nonce}.{extension}"

    def owns(self, session: StreamSession) -> bool:
        """Check stream identity so old responses cannot reacquire playback."""
        with self.lock:
            return self.active is session and not session.closed

    def subscribed(self, session: StreamSession) -> None:
        """Release native preroll once, only after an active subscriber receives TS."""
        with self.lock:
            if not self.owns(session) or self.subscribe_callback is None:
                return
            with session.condition:
                # EOF already released every source byte; its peer may be gone.
                if (
                    not session.await_subscriber
                    or session.subscribed
                    or session.finished
                    or not session.requested
                ):
                    return
                if self.subscribe_callback(session):
                    session.subscribed = True
                    _LOG.info("stage=receiver_subscribed")
                    return
        _LOG.warning("stage=receiver_subscription_failed")
        self.revoke(session)

    def active_dispatched(self) -> StreamSession | None:
        """Keep host polling completely inactive until a real media start was sent."""
        with self.lock:
            active = self.active
            return (
                active
                if active is not None and active.dispatched and not active.closed
                else None
            )

    def _start(
        self,
        nonce: str,
        pid: int,
        *,
        await_subscriber: bool = False,
        container: str = "mpegts",
    ) -> None:
        old = None
        with self.lock:
            if nonce in self.retired:
                return
            if self.active is not None and self.active.nonce == nonce:
                return
            old = self.active
            self.active = StreamSession(
                nonce,
                pid,
                self.config.buffer_bytes,
                await_subscriber=await_subscriber,
                container=container,
            )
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
        await_subscriber = event.get("await_subscriber", False)
        container = event.get("container", "mpegts")
        if (
            operation == "start"
            and event.get("video_codec") == "h264"
            and isinstance(await_subscriber, bool)
            and container in ("mpegts", "flv")
        ):
            self._start(
                nonce, pid, await_subscriber=await_subscriber, container=container
            )
            return
        active = self.session(nonce)
        if active is None or active.pid != pid:
            return
        if operation == "eof":
            active.finish()
            _LOG.info("stage=stream_eof")
        elif operation in {"end", "error"}:
            self.end(active)
        elif operation in {"pause", "resume"} and active.requested:
            self.actions.submit(operation, active)

    def transport(self, packet: bytes, pid: int, container: str = "mpegts") -> None:
        """Accept only the selected format from the current authenticated child."""
        if len(packet) < _NATIVE_MEDIA_MIN:
            return
        nonce, payload = packet[:8].hex(), packet[8:]
        if len(payload) > _MAX_PACKET:
            return
        if container == "mpegts" and (
            len(payload) % _TS_SIZE
            or any(payload[i] != _TS_SYNC for i in range(0, len(payload), _TS_SIZE))
        ):
            return
        active = self.session(nonce)
        if active is None or active.pid != pid or active.container != container:
            return
        try:
            ready = active.append(payload)
        except ValueError:
            _LOG.warning("stage=native_transport_rejected container=%s", container)
            self.revoke(active)
            return
        if ready:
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

    def _retire(self, session: StreamSession) -> bool:
        if self.active is session:
            self.active = None
        needs_stop = session.close()
        self.retired[session.nonce] = time.monotonic()
        while len(self.retired) > _MAX_RETIRED_SESSIONS:
            self.retired.popitem(last=False)
        return needs_stop

    def end(self, session: StreamSession) -> None:
        """Retire exactly once before sending its authenticated cancellation."""
        with self.lock:
            needs_stop = self._retire(session)
        if needs_stop:
            self.actions.submit("stop", session)

    def revoke(self, session: StreamSession) -> None:
        """Fence ownership and signal only its still-current receiver atomically."""
        with self.lock:
            if self.active is not session or session.closed:
                return
            needs_stop = self._retire(session)
            try:
                if not session.finished:
                    self.terminate_child(session.pid)
            except Exception as error:  # noqa: BLE001 - preserve revocation and worker liveness.
                _LOG.warning(
                    "stage=receiver_cancel_failed error_class=%s", type(error).__name__
                )
        if needs_stop:
            self.actions.submit("stop", session)

    def disconnected(self, pid: int) -> None:
        """Release playback when the owning native IPC connection disappears."""
        with self.lock:
            active = self.active
        if active is not None and active.pid == pid and not active.finished:
            self.end(active)

    def health(self) -> dict[str, object]:
        """Expose state and bounded counts without credentials or stream nonces."""
        with self.lock:
            active = self.active
            result: dict[str, object] = {
                "state": "idle",
                "buffer_bytes": 0,
                "join_ready": False,
            }
            if active is not None:
                with active.condition:
                    result = {
                        "state": "draining"
                        if active.finished
                        else ("streaming" if active.requested else "pending"),
                        "buffer_bytes": active.size,
                        "join_ready": bool(active.index.points),
                    }
        return result | self.actions.diagnostics()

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
    request_queue_size = 16

    def __init__(self, relay: AirPlayRelay) -> None:
        """Initialize the owned lifecycle state and its bounded resources."""
        self.relay = relay
        self.stream_slots = threading.BoundedSemaphore(2)
        self.request_slots = threading.BoundedSemaphore(_HTTP_HANDLERS)
        super().__init__(("127.0.0.1", relay.config.http_port), StreamHandler)

    def process_request(self, request: socket.socket, client_address: object) -> None:
        """Reserve a bounded handler before allocating any new thread."""
        if not self.request_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception as error:  # noqa: BLE001 - thread exhaustion must not kill the accept loop.
            self.request_slots.release()
            self.shutdown_request(request)
            _LOG.warning(
                "stage=http_handler_unavailable error_class=%s", type(error).__name__
            )

    def process_request_thread(
        self, request: socket.socket, client_address: object
    ) -> None:
        """Release a handler slot even if request parsing or writing fails."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.request_slots.release()

    def handle_error(self, _request: socket.socket, _client_address: object) -> None:
        """Keep raw HTTP data, nonce URLs and exception messages out of logs."""
        _LOG.warning(
            "stage=http_request_failed error_class=%s", type(sys.exception()).__name__
        )


class StreamHandler(http.server.BaseHTTPRequestHandler):
    """Deliver one continuous nonce-scoped transport stream with no redirects."""

    server: StreamHTTP
    timeout = _HTTP_TIMEOUT

    def log_message(self, *_args: object) -> None:
        """Keep session URLs and private details out of access logs."""

    def do_HEAD(self) -> None:
        """Answer Kodi metadata probes without joining, buffering, or waking media."""
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            self.send_error(400)
            return
        if self.path == "/health":
            self._health(head_only=True)
            return
        match = _MEDIA_PATH.fullmatch(self.path)
        active = self.server.relay.session(match[1]) if match else None
        if active is None or match[2] not in {"m3u", active.extension}:
            self.send_error(404)
            return
        if match[2] == "m3u":
            self._playlist(active, head_only=True)
        else:
            self._stream_headers(active)

    def do_GET(self) -> None:
        """Serve readiness diagnostics or an active transport stream."""
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            self.send_error(400)
            return
        if self.path == "/health":
            self._health()
            return
        match = _MEDIA_PATH.fullmatch(self.path)
        active = self.server.relay.session(match[1]) if match else None
        if active is None or match[2] not in {"m3u", active.extension}:
            self.send_error(404)
            return
        if match[2] == "m3u":
            self._playlist(active)
            return
        if not self.server.stream_slots.acquire(blocking=False):
            self.send_error(503)
            return
        try:
            cursor = active.cursor()
            if cursor is None:
                self.send_error(503)
                return
            self._stream(active, cursor)
        finally:
            self.server.stream_slots.release()

    def _health(self, *, head_only: bool = False) -> None:
        raw = json.dumps(self.server.relay.health()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if not head_only:
            self.wfile.write(raw)

    def _playlist(self, active: StreamSession, *, head_only: bool = False) -> None:
        # Kodi applies these native CFileItem properties from M3U before opening
        # the one media item. Its underlying identity remains the same nonce URL.
        inputstream = (
            "#KODIPROP:inputstream=inputstream.ha-airplay\n"
            if active.container == "flv"
            else ""
        )
        raw = (
            "#EXTM3U\n" + inputstream + "#KODIPROP:isrealtimestream=true\n"
            f"#KODIPROP:mimetype={active.mime_type}\n"
            "#EXTINF:-1,AirPlay\n"
            f"http://127.0.0.1:{self.server.server_port}/airplay/{active.nonce}.{active.extension}\n"
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head_only:
            self.wfile.write(raw)

    def _stream_headers(self, active: StreamSession) -> None:
        self.send_response(200)
        self.send_header("Content-Type", active.mime_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Accept-Ranges", "none")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _stream(self, active: StreamSession, initial: tuple[int, bytes]) -> None:
        self._stream_headers(active)
        _LOG.info("stage=stream_joined container=%s", active.container)
        started = time.monotonic()
        transferred = 0
        padding_packets = 0
        try:
            cursor, initial_payload = initial
            self.wfile.write(initial_payload)
            self.wfile.flush()
            transferred += len(initial_payload)
            self.server.relay.subscribed(active)
            while (chunk := active.read(cursor)) is not None:
                cursor, payload = chunk
                if not payload:
                    # Both keepalives preserve a legal request-side half-close.
                    # FLV clock observations are a separate data track: they let
                    # stock Kodi yield its synchronous read without fake media.
                    # Complete native records are the only insertion boundary.
                    payload = active.clock_tag()
                    padding_packets += 1
                self.wfile.write(payload)
                self.wfile.flush()
                transferred += len(payload)
        except (OSError, TimeoutError):
            return
        finally:
            _LOG.info(
                "stage=stream_finished bytes=%d elapsed=%.3fs padding_packets=%d",
                transferred,
                time.monotonic() - started,
                padding_packets,
            )


class NativeSocket:
    """Accept media only from the exact child PID over a private sequenced socket."""

    def __init__(
        self, path: Path, relay: AirPlayRelay, child_pid: Callable[[], int | None]
    ) -> None:
        """Initialize the owned lifecycle state and its bounded resources."""
        self.path, self.relay, self.child_pid = path, relay, child_pid
        self.stopping = threading.Event()
        self.peer_lock = threading.Lock()
        self.connection: tuple[int, socket.socket] | None = None
        self.relay.subscribe_callback = self.subscribed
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

    def subscribed(self, session: StreamSession) -> bool:
        """Send one bounded readiness receipt to the authenticated matching child."""
        packet = (
            b"J"
            + json.dumps(
                {"protocol": 1, "event": "subscribed", "session": session.nonce},
                separators=(",", ":"),
            ).encode()
        )
        with self.peer_lock:
            current = self.connection
            if current is None or current[0] != session.pid:
                return False
            try:
                return current[1].send(
                    packet, socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL
                ) == len(packet)
            except OSError:
                _LOG.warning("stage=receiver_subscription_unavailable")
                return False

    def _listen(self) -> None:
        while not self.stopping.is_set():
            try:
                connection, _ = self.socket.accept()
            except OSError:
                return
            with connection:
                try:
                    self._peer(connection)
                except Exception as error:  # noqa: BLE001 - one failed peer must not kill IPC admission.
                    _LOG.warning(
                        "stage=native_peer_failed error_class=%s", type(error).__name__
                    )

    def _peer(self, connection: socket.socket) -> None:
        credentials = connection.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
        pid, uid, _gid = struct.unpack("3i", credentials)
        if uid != os.getuid() or pid != self.child_pid():
            return
        reason, error_number = "unexpected_exception", 0
        try:
            reason = self._packets(connection, pid)
        except OSError as error:
            reason, error_number = "receive_error", error.errno or 0
        finally:
            _LOG.info(
                "stage=native_peer_finished reason=%s errno=%d", reason, error_number
            )
            with self.peer_lock:
                if self.connection == (pid, connection):
                    self.connection = None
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

    def _packets(self, connection: socket.socket, pid: int) -> str:
        """Name only fixed transport outcomes; never include packet contents."""
        hello = False
        while not self.stopping.is_set():
            packet, _ancillary, flags, _address = connection.recvmsg(65536)
            if not packet:
                return "peer_eof"
            if flags & socket.MSG_TRUNC:
                return "truncated_packet"
            if not hello:
                hello = self._hello(packet)
                if not hello:
                    return "invalid_hello"
                with self.peer_lock:
                    self.connection = (pid, connection)
            elif packet[:1] == b"J":
                self.relay.event(packet[1:], pid)
            elif packet[:1] in {b"T", b"F"}:
                container = "flv" if packet[:1] == b"F" else "mpegts"
                self.relay.transport(packet[1:], pid, container)
        return "server_stopping"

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
        self.terminating_child: subprocess.Popen[bytes] | None = None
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
        """Signal each matching child once, even while the main thread reaps it."""
        with self.condition:
            child = self.child
            if (
                child is None
                or child.pid != pid
                or child is self.terminating_child
                or child.poll() is not None
            ):
                return
            self.terminating_child = child
            with contextlib.suppress(ProcessLookupError):
                child.terminate()
        try:
            threading.Thread(
                target=self._reap_cancelled, args=(child,), daemon=True
            ).start()
        except RuntimeError:
            _LOG.warning("stage=receiver_reaper_unavailable")
            with contextlib.suppress(ProcessLookupError):
                child.kill()

    @staticmethod
    def _reap_cancelled(child: subprocess.Popen[bytes]) -> None:
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                child.kill()
        except OSError as error:
            _LOG.warning(
                "stage=receiver_reap_failed error_class=%s", type(error).__name__
            )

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
            if self.terminating_child is child:
                self.terminating_child = None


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
