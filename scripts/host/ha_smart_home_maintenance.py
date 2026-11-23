#!/usr/bin/env python3
# Copyright (c) 2026 Alex Mextner
"""Internal scoped HA restart guard used by the existing reload/fail-safe scripts."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import http.client
import json
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from ha_smart_home_common import (
    HA,
    HA_MAINTENANCE,
    ha_token,
    identity,
    maintenance_owner,
    marker_snapshot,
    request_json,
    structured_owner_status,
)
from ha_smart_home_recovery import LOG, init_log

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import FrameType

DOCKER_TIMEOUT = 180
READINESS_TIMEOUT = 120


def sync_parent() -> None:
    """Make marker creation/removal visible before a restart or resumed detection."""
    descriptor = os.open(HA_MAINTENANCE.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def wait_ready(token: str) -> bool:
    """Recheck only this known pending restart, with a finite readiness deadline."""
    deadline = time.monotonic() + READINESS_TIMEOUT
    delay = 1
    while time.monotonic() < deadline:
        try:
            current = request_json(HA + "/api/config", token, deadline_seconds=2)
            if (
                isinstance(current, dict)
                and current.get("state") == "RUNNING"
                and current.get("recovery_mode") is False
                and current.get("safe_mode") is False
            ):
                return True
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            pass
        time.sleep(min(delay, max(0, deadline - time.monotonic())))
        delay = min(delay * 2, 5)
    return False


def remove_matching(raw: bytes, inode: tuple[int, int]) -> None:
    """Remove only the exact preimage while our restart guard remains held."""
    try:
        current, current_inode = marker_snapshot(HA_MAINTENANCE)
    except (OSError, ValueError):
        return
    if current == raw and current_inode == inode:
        HA_MAINTENANCE.unlink()
        sync_parent()


def claim_marker(owner: dict) -> tuple[bytes, tuple[int, int]]:
    """Recover only our proven ended owner; preserve every ambiguous foreign lock."""
    try:
        previous, inode = marker_snapshot(HA_MAINTENANCE)
    except FileNotFoundError:
        pass
    else:
        if structured_owner_status(previous.decode()) != "stale":
            message = "maintenance_owner_present_or_unknown"
            raise FileExistsError(message)
        remove_matching(previous, inode)
    descriptor, temporary = tempfile.mkstemp(
        dir=HA_MAINTENANCE.parent, prefix=HA_MAINTENANCE.name + ".pending-"
    )
    raw = (json.dumps(owner, sort_keys=True, separators=(",", ":")) + "\n").encode()
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            metadata = os.fstat(stream.fileno())
        # link is atomic and refuses any existing marker; partial JSON is never visible.
        os.link(temporary, HA_MAINTENANCE, follow_symlinks=False)
        sync_parent()
    finally:
        Path(temporary).unlink()
    return raw, (metadata.st_dev, metadata.st_ino)


@contextlib.contextmanager
def owned_marker() -> Iterator[None]:
    """Serialize reclaim, create, operation and release under one kernel flock."""
    owner = maintenance_owner()
    guard = HA_MAINTENANCE.with_name(HA_MAINTENANCE.name + ".guard")
    descriptor = os.open(
        guard, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
    )
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o022
        ):
            message = "maintenance_guard_untrusted"
            raise ValueError(message)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raw, inode = claim_marker(owner)
        try:
            yield
        finally:
            remove_matching(raw, inode)
    finally:
        os.close(descriptor)


def terminate(signum: int, _frame: FrameType | None) -> None:
    """Run the owner cleanup when the operator sends TERM or HUP."""
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def termination_cleanup() -> Iterator[None]:
    """Temporarily route termination through the marker's ordinary finally block."""
    previous = {
        sig: signal.signal(sig, terminate) for sig in (signal.SIGTERM, signal.SIGHUP)
    }
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def restart(container: str) -> int:
    """Hold an exclusive owner marker through command completion and HA readiness."""
    if not identity(container):
        message = "invalid_ha_container"
        raise ValueError(message)
    docker = shutil.which("docker")
    if docker is None:
        message = "docker_unavailable"
        raise FileNotFoundError(message)
    token = ha_token()
    with termination_cleanup(), owned_marker():
        try:
            result = subprocess.run(  # noqa: S603 - fixed Docker operation and validated local container identity.
                [docker, "restart", container], check=False, timeout=DOCKER_TIMEOUT
            )
            status = result.returncode
        except subprocess.TimeoutExpired:
            # Docker's daemon may still be completing the restart after its CLI died.
            LOG.warning("Planned HA restart command timed out; readiness still pending")
            status = 1
        ready = wait_ready(token)
        LOG.info("Planned HA restart command_status=%s readiness=%s", status, ready)
        return status or (0 if ready else 1)


def main() -> None:
    """Keep the existing reload commands as the public entry points."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", default="homeassistant-homeassistant-1")
    try:
        init_log()
        status = restart(parser.parse_args().container)
    except Exception as error:  # noqa: BLE001 - sanitize the command-line boundary, including log/token setup failures.
        LOG.error("Planned HA restart failed: %s", type(error).__name__)
        status = 1
    raise SystemExit(status)


if __name__ == "__main__":
    main()
