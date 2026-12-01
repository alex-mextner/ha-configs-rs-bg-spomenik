# Copyright (C) 2026 alex-mextner
# ruff: noqa: INP001
# Kodi loads modules from a literal addon ID directory, not a Python package.
"""Observe native cast end callbacks without waking, polling or controlling Kodi."""

from __future__ import annotations

import os
import queue
import re
import stat
import tempfile
import time
from contextlib import suppress
from pathlib import Path

import xbmc
import xbmcvfs
from cast_events import NativeEndObserver, post_event

PREFIX = "ha-kodi-phone-events-"
LOG_NAME = re.compile(re.escape(PREFIX) + r"(?P<pid>[0-9]+)-[A-Za-z0-9_-]+\.log")
LOG_LIMIT = 64 * 1024
LOG_KEEP = 16
RECENT_SECONDS = 120
PRIVATE_FILE = 0o600


def owned_log_mtime(path: Path) -> float | None:
    """Prune only finished process logs with our private ownership marker."""
    match = LOG_NAME.fullmatch(path.name)
    if match is None or (Path("/proc") / match["pid"]).exists():
        return None
    try:
        metadata = path.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) != PRIVATE_FILE
        ):
            return None
        with path.open(encoding="utf-8") as stream:
            first = stream.readline(512)
        if " starting log=" + str(path) not in first:
            return None
    except (OSError, UnicodeError):
        return None
    return metadata.st_mtime


class EventLog:
    """Retain small private automatic logs containing only safe event metadata."""

    def __init__(self) -> None:
        """Create the owned bounded run log before any callback work."""
        directory = Path("/tmp")  # noqa: S108 - owned unique private automatic logs
        descriptor, name = tempfile.mkstemp(
            prefix=PREFIX + str(os.getpid()) + "-", suffix=".log", dir=directory
        )
        os.fchmod(descriptor, PRIVATE_FILE)
        self.path = Path(name)
        self.stream = os.fdopen(descriptor, "w+", encoding="utf-8")
        self.record("starting")
        candidates = []
        for path in directory.glob(PREFIX + "*.log"):
            stamp = owned_log_mtime(path)
            if stamp is not None:
                candidates.append((stamp, path))
        for stamp, path in sorted(candidates, reverse=True)[LOG_KEEP:]:
            if path != self.path and time.time() - stamp > RECENT_SECONDS:
                path.unlink(missing_ok=True)

    def record(self, message: str) -> None:
        """Exclude stream URLs, request IDs, pairing data and exception bodies."""
        if self.stream.tell() >= LOG_LIMIT:
            self.stream.seek(0)
            self.stream.truncate()
            self.stream.write(f"{time.time():.3f} starting log={self.path}\n")
        self.stream.write(f"{time.time():.3f} {message} log={self.path}\n")
        self.stream.flush()

    def close(self) -> None:
        """Finish the run log without removing its diagnostic evidence."""
        self.record("completed")
        self.stream.close()


class ObservedPlayer(xbmc.Player):
    """Translate only actual Kodi lifecycle callbacks into bounded observations."""

    def __init__(self, observer: NativeEndObserver, pending: queue.Queue) -> None:
        """Retain callback state without inspecting native playback."""
        super().__init__()
        self.observer = observer
        self.pending = pending

    def onAVStarted(self) -> None:  # noqa: N802 - Kodi callback name
        """Capture a native AV start only for a matching cast receipt."""
        try:
            self.observer.started(self.getPlayingFile())
        except RuntimeError:
            self.observer.stopped()

    def onPlayBackStopped(self) -> None:  # noqa: N802 - Kodi callback name
        """Clear ownership on every explicit stop or replacement."""
        self.observer.stopped()

    def onPlayBackError(self) -> None:  # noqa: N802 - Kodi callback name
        """Prevent a playback error from advancing the queue."""
        self.observer.stopped()

    def onPlayBackEnded(self) -> None:  # noqa: N802 - Kodi callback name
        """Enqueue one correlated natural completion without media actions."""
        event = self.observer.ended()
        if event is not None:
            # Losing a completion stops auto-next; it must not create intent.
            with suppress(queue.Full):
                self.pending.put_nowait(event)


def run() -> None:
    """Wait for native events; idle work is only the abort wait and empty queue."""
    log = EventLog()
    home = Path(xbmcvfs.translatePath("special://home/")).parent
    config = home / ".config/ha-host-actions"
    pending = queue.Queue(maxsize=4)
    observer = NativeEndObserver(config / "youtube-cast")
    player = ObservedPlayer(observer, pending)
    monitor = xbmc.Monitor()
    try:
        while not monitor.waitForAbort(0.5):
            try:
                event = pending.get_nowait()
            except queue.Empty:
                continue
            try:
                accepted = post_event(config, event)
                log.record("end_accepted" if accepted else "end_rejected")
            except Exception as error:  # noqa: BLE001 - sanitized observation boundary
                log.record("event_failed type=" + type(error).__name__)
    finally:
        del player
        log.close()


if __name__ == "__main__":
    run()
