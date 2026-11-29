# Copyright (C) 2026 alex-mextner
# ruff: noqa: INP001
# Kodi loads modules from a literal addon ID directory, not a Python package.
"""Read-only Kodi callback correlation for the separate phone namespace."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

MANIFEST_BASE = "http://172.20.0.1:8787/kodi/cast/manifest?request_id="
ADAPTER_BASE = "plugin://plugin.video.hayoutube/?namespace=cast&request_id="
EVENT_URL = "http://172.20.0.1:8787/kodi/cast/event"
MAX_STATE = 128 * 1024
MAX_TOKEN = 4096
PRIVATE_FILE = 0o600
CONFLICT_STATUS = 409


def digest(value: str) -> str:
    """Retain native identity without persisting a media URL."""
    return hashlib.sha256(value.encode()).hexdigest()


def private_bytes(path: Path, limit: int) -> bytes:
    """Read bounded owned private regular files without following symlinks."""
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != PRIVATE_FILE
    ):
        message = "private_state_required"
        raise ValueError(message)
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        message = "private_state_oversize"
        raise ValueError(message)
    return data


def request_id(file: str) -> str | None:
    """Recognize only our exact manifest or adapter URI with a canonical UUID."""
    if not isinstance(file, str):
        return None
    for prefix in (MANIFEST_BASE, ADAPTER_BASE):
        if file.startswith(prefix):
            value = file[len(prefix) :]
            try:
                return value if str(UUID(value)) == value else None
            except ValueError:
                return None
    return None


def native_identity(state: Path, file: str) -> dict[str, str] | None:
    """Match an actual native start against the active or current pending receipt."""
    try:
        identity = request_id(file)
        if identity is None:
            return None
        value = json.loads(private_bytes(state / "playback.json", MAX_STATE))
        actual = digest(file)
        for key in ("active", "pending"):
            row = value.get(key)
            if not isinstance(row, dict):
                continue
            request = row["request"]
            session = request["session_id"]
            if (
                request["request_id"] == identity
                and str(UUID(session)) == session
                and row["phase"] in {"opening", "playing"}
                and actual in {row["file_sha256"], row["open_sha256"]}
            ):
                return {
                    "event": "ended",
                    "request_id": identity,
                    "session_id": session,
                    "file_sha256": actual,
                }
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    return None


class NativeEndObserver:
    """Require an AV-start callback and distinguish natural end from stop."""

    def __init__(self, state: Path) -> None:
        """Construct without any file, player or network read."""
        self.state = state
        self.lock = threading.Lock()
        self.file: str | None = None

    def started(self, file: str) -> None:
        """Capture only currently admitted cast playback; foreign starts clear it."""
        with self.lock:
            self.file = file if native_identity(self.state, file) is not None else None

    def stopped(self) -> None:
        """Prevent a manual stop, replacement or error from advancing the queue."""
        with self.lock:
            self.file = None

    def ended(self) -> dict[str, str] | None:
        """Consume the exact natural end once; the bridge rechecks current intent."""
        with self.lock:
            file, self.file = self.file, None
        return native_identity(self.state, file) if file is not None else None


class NoRedirect(HTTPRedirectHandler):
    """Keep the host token at its one configured local origin."""

    def redirect_request(
        self,
        _request: Any,
        _response: Any,
        _code: int,
        _message: str,
        _headers: Any,
        _url: str,
    ) -> None:
        """Reject every redirect before forwarding the host credential."""
        message = "event_redirect_refused"
        raise ValueError(message)


def post_event(config: Path, event: dict[str, str]) -> bool:
    """Send one bounded authenticated observation, never a media action."""
    token = private_bytes(config / "token", MAX_TOKEN).decode().strip()
    if not token or any(char in token for char in "\r\n"):
        message = "event_token_invalid"
        raise ValueError(message)
    request = Request(  # noqa: S310, RUF100 - Ruff 0.15/0.16 differ; fixed local bridge; redirects rejected
        EVENT_URL,
        data=json.dumps(event).encode(),
        headers={"Content-Type": "application/json", "X-HA-Host-Token": token},
    )
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(
            request, timeout=2
        ) as response:
            value: Any = json.loads(response.read(4097))
    except HTTPError as error:
        if error.code == CONFLICT_STATUS:
            return False
        raise
    return (
        isinstance(value, dict)
        and value.get("ok") is True
        and value.get("accepted") is True
    )
