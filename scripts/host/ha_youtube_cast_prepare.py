# Copyright (C) 2026 alex-mextner
"""Prepare public YouTube DASH in a bounded child process and a separate cast state."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import runpy
import signal
import stat
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any


def _bootstrap_host_modules() -> None:
    """Check the installed code directory and bootstrap before executing it."""
    root = Path(__file__).resolve().parent
    bootstrap = root / "ha_host_bundle.py"
    for source, kind in ((root, stat.S_IFDIR), (bootstrap, stat.S_IFREG)):
        metadata = source.lstat()
        if (
            stat.S_IFMT(metadata.st_mode) != kind
            or metadata.st_uid not in {0, os.getuid()}
            or metadata.st_mode & 0o022
        ):
            message = "untrusted_bundle_bootstrap"
            raise ImportError(message)
    runpy.run_path(str(Path(__file__).resolve().with_name("ha_host_bundle.py")))[
        "load"
    ](
        __file__,
        (
            "ha_kodi_youtube_resolve",
            "ha_youtube_cast_backend",
        ),
    )


_bootstrap_host_modules()

import ha_kodi_youtube_resolve as provider  # noqa: E402 - verified isolated bundle
from ha_youtube_cast import CastRejected, CastRequest, reject  # noqa: E402
from ha_youtube_cast_backend import (  # noqa: E402 - verified isolated bundle
    adapter_url,
    canonical_uuid,
    manifest_url,
    private_json,
    validate_request,
)

if TYPE_CHECKING:
    import threading

PREPARE_TIMEOUT = 20.0
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_RESULT_BYTES = 64 * 1024
RETENTION_SECONDS = 86400
ACTIVE_GRACE_SECONDS = 120
KNOWN_FILES = {
    "owner.json",
    "manifest.mpd",
    "descriptor.json",
    ".owner.tmp",
    ".manifest.tmp",
    ".descriptor.tmp",
}
OWNER = "ha-youtube-cast"
PRIVATE_FILE = 0o600
PRIVATE_DIRECTORY = 0o700


def selected_requests(state: Path) -> set[str] | None:
    """Retain all selected requests and skip deletion for malformed state."""
    try:
        current = private_json(state / "current-request.json")
        value = private_json(state / "playback.json")
        protected = {canonical_uuid(current["request_id"])}
        for kind in ("active", "pending"):
            row = value[kind]
            if row is not None:
                protected.add(canonical_uuid(row["request"]["request_id"]))
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return protected


def allowed_request(state: Path, request_id: str) -> bool:
    """Serve the active MPD during replacement, while fencing obsolete preparations."""
    value = private_json(state / "playback.json")
    active = value.get("active")
    if active is not None and active["request"]["request_id"] == request_id:
        return True
    pending = value.get("pending")
    if (
        pending is not None
        and pending["request"]["request_id"] == request_id
        and pending.get("phase") in {"opening", "stopping"}
    ):
        return True
    current = private_json(state / "current-request.json")
    return bool(
        pending is not None
        and pending["request"]["request_id"] == request_id
        and current.get("request_id") == request_id
    )


def owned_age(directory: Path) -> float | None:
    """Recognize complete or interrupted directories created by this helper only."""
    try:
        canonical_uuid(directory.name)
        metadata = directory.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) != PRIVATE_DIRECTORY
        ):
            return None
        for path in directory.iterdir():
            metadata = path.lstat()
            if (
                path.name not in KNOWN_FILES
                or not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) != PRIVATE_FILE
            ):
                return None
        marker = private_json(directory / "owner.json")
        if (
            marker.get("owner") != OWNER
            or marker.get("version") != 1
            or marker.get("request_id") != directory.name
        ):
            return None
        created = marker["created_at"]
        if isinstance(created, bool) or not isinstance(created, (int, float)):
            return None
        if not math.isfinite(created) or created < 0:
            reject("owned_timestamp_invalid")
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return created


def _remove_obsolete(state: Path, directory: Path) -> bool:
    latest = selected_requests(state)
    if latest is None:
        return False
    if directory.name in latest or owned_age(directory) is None:
        return True
    for path in directory.iterdir():
        path.unlink()
    directory.rmdir()
    return True


def cleanup(state: Path, *, keep: int = 16) -> None:
    """Bound obsolete owned manifests and preserve current or unknown directories."""
    protected = selected_requests(state)
    requests = state / "requests"
    if protected is None or requests.is_symlink() or not requests.is_dir():
        return
    now = time.time()
    owned = []
    for directory in requests.iterdir():
        created = owned_age(directory)
        if created is not None and directory.name not in protected:
            owned.append((created, directory))
    for index, (created, directory) in enumerate(sorted(owned, reverse=True)):
        if now - created < ACTIVE_GRACE_SECONDS:
            continue
        if index < keep and now - created < RETENTION_SECONDS:
            continue
        if not _remove_obsolete(state, directory):
            return


def require_current(state: Path, request_id: str) -> None:
    """Check the generation before and after every expensive/preparation step."""
    if private_json(state / "current-request.json").get("request_id") != request_id:
        reject("request_cancelled")


def prepare_request(
    request: CastRequest, state: Path, home: Path, log: provider.SafeLog
) -> dict[str, str]:
    """Reuse the actual pinned SmartTube provider and DASH builder."""
    validate_request(request)
    require_current(state, request.request_id)
    provider.private_directory(state)
    provider.private_directory(state / "requests")
    cleanup(state)
    directory = state / "requests" / request.request_id
    directory.mkdir(mode=0o700, exist_ok=False)
    provider.atomic_private_write(
        directory / "owner.json",
        json.dumps(
            {
                "owner": OWNER,
                "version": 1,
                "request_id": request.request_id,
                "created_at": time.time(),
            }
        ).encode(),
        ".owner.tmp",
    )
    prepared = provider.prepare_smarttube(request.video_id, home, log)
    require_current(state, request.request_id)
    payload = prepared["payload"]
    manifest = directory / "manifest.mpd"
    descriptor = {
        "version": 1,
        "namespace": "cast",
        "request_id": request.request_id,
        "session_id": request.session_id,
        "video_id": request.video_id,
        "file": manifest_url(request.request_id),
        "manifest_file": str(manifest),
        "title": prepared["title"],
        "manifest_sha256": hashlib.sha256(payload).hexdigest(),
        "headers": prepared["headers"],
        "width": prepared["width"],
        "height": prepared["height"],
        "created_at": time.time(),
    }
    provider.atomic_private_write(manifest, payload, ".manifest.tmp")
    require_current(state, request.request_id)
    provider.atomic_private_write(
        directory / "descriptor.json",
        json.dumps(descriptor, ensure_ascii=False).encode(),
        ".descriptor.tmp",
    )
    require_current(state, request.request_id)
    return {
        "file": descriptor["file"],
        "open_file": adapter_url(request.request_id),
        "title": descriptor["title"],
    }


def read_manifest(state: Path, query: dict[str, list[str]]) -> bytes:
    """Serve only a hash-verified active or current-pending cast manifest."""
    try:
        if set(query) != {"request_id"} or len(query["request_id"]) != 1:
            reject("invalid_request")
        request_id = canonical_uuid(query["request_id"][0])
        if not allowed_request(state, request_id):
            reject("request_cancelled")
        directory = state / "requests" / request_id
        if (
            state.is_symlink()
            or (state / "requests").is_symlink()
            or directory.is_symlink()
        ):
            reject("manifest_unavailable")
        descriptor = private_json(directory / "descriptor.json")
        manifest = directory / "manifest.mpd"
        expected = {
            "version": 1,
            "namespace": "cast",
            "request_id": request_id,
            "manifest_file": str(manifest),
        }
        if any(descriptor.get(key) != value for key, value in expected.items()):
            reject("manifest_unavailable")
        metadata = manifest.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) != PRIVATE_FILE
        ):
            reject("manifest_unavailable")
        with manifest.open("rb") as stream:
            payload = stream.read(MAX_MANIFEST_BYTES + 1)
        if not 0 < len(payload) <= MAX_MANIFEST_BYTES or hashlib.sha256(
            payload
        ).hexdigest() != descriptor.get("manifest_sha256"):
            reject("manifest_changed")
        if not allowed_request(state, request_id):
            reject("request_cancelled")
    except (OSError, ValueError, TypeError, KeyError) as error:
        if isinstance(error, CastRejected):
            raise
        reject("manifest_unavailable")
    return payload


def reap(process: subprocess.Popen[str]) -> None:
    """Terminate and reap the whole owned child group on every exit."""
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.communicate(timeout=2)


def prepare_subprocess(
    request: CastRequest, state: Path, cancelled: threading.Event, deadline: float
) -> dict[str, Any]:
    """Keep slow network work out of Kodi and prevent late asynchronous replacement."""
    validate_request(request)
    expected = Path.home() / ".config/ha-host-actions/youtube-cast"
    if state != expected:
        reject("cast_state_path_invalid")
    command = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "--request-id=" + request.request_id,
        "--session-id=" + request.session_id,
        "--command-id=" + request.command_id,
        "--video-id=" + request.video_id,
    ]
    process = subprocess.Popen(  # noqa: S603 - fixed installed helper and validated scalar IDs
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    limit = min(deadline, time.monotonic() + PREPARE_TIMEOUT)
    try:
        while True:
            if cancelled.is_set() or time.monotonic() >= limit:
                reject("request_cancelled")
            try:
                stdout, _ = process.communicate(
                    timeout=min(0.2, limit - time.monotonic())
                )
                break
            except subprocess.TimeoutExpired:
                continue
        if process.returncode != 0 or len(stdout) > MAX_RESULT_BYTES:
            reject("cast_prepare_failed")
        value = json.loads(stdout)
        if not isinstance(value, dict):
            reject("cast_prepare_failed")
        return value
    finally:
        reap(process)


def main() -> int:
    """Run only the fixed cast preparation namespace with private automatic logging."""
    log = provider.SafeLog()
    code = 1
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        for name in ("request-id", "session-id", "command-id", "video-id"):
            parser.add_argument("--" + name, required=True)
        args = parser.parse_args()
        request = CastRequest(
            args.session_id, args.request_id, args.command_id, args.video_id, 0.0
        )
        signal.signal(signal.SIGTERM, provider.cancel)
        signal.signal(signal.SIGALRM, provider.cancel)
        signal.alarm(int(PREPARE_TIMEOUT))
        home = Path.home()
        result = prepare_request(
            request, home / ".config/ha-host-actions/youtube-cast", home, log
        )
        print(json.dumps(result, ensure_ascii=False), flush=True)  # noqa: T201 - private helper result
        code = 0
    except Exception as error:  # noqa: BLE001 - never expose signed provider data
        log.write("cast_prepare_failed type=" + type(error).__name__)
    finally:
        signal.alarm(0)
        log.finish(code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
