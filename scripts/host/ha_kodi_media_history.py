#!/usr/bin/env python3
"""Import existing Kodi watched/resume state without starting or cleaning Kodi."""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ha_kodi_media import (
    VIDEO_SUFFIXES,
    MediaCatalog,
    MediaController,
    MediaError,
    MediaServices,
)
from ha_kodi_media_lock import CatalogInUseError, CatalogWriterLease

JsonObject = dict[str, Any]
RPC = Callable[[str, JsonObject], Any]


_ENVIRONMENT_BLANK = " \t\r"
_SURROGATE_START, _SURROGATE_END = 0xD800, 0xDFFF
_NONCHARACTER_START, _NONCHARACTER_END = 0xFDD0, 0xFDEF


class _EnvironmentValue:
    """Read one systemd EnvironmentFile value without shell evaluation."""

    def __init__(self, text: str, position: int) -> None:
        self.text = text
        self.position = position
        self.output: list[str] = []
        self.mode = "leading"
        self.trailing: int | None = None
        self.done = False

    def append(self, character: str, *, trim: bool = False) -> None:
        """Remember only unquoted, unescaped trailing whitespace for removal."""
        if trim:
            if self.trailing is None:
                self.trailing = len(self.output)
        else:
            self.trailing = None
        self.output.append(character)

    def escaped(self, *, double_quoted: bool = False) -> None:
        """Implement literal POSIX escapes without expansion or substitution."""
        if not double_quoted:
            self.trailing = None
        if self.position >= len(self.text):
            return
        character = self.text[self.position]
        self.position += 1
        if character == "\n":
            return
        if double_quoted and character not in ('"', "\\", chr(96), "$"):
            self.append("\\")
        self.append(character)

    def leading(self, character: str) -> None:
        """Discard whitespace outside a quoted or unquoted value."""
        if character in _ENVIRONMENT_BLANK:
            return
        if character in ("'", '"'):
            self.mode = character
        else:
            self.mode = "plain"
            self.plain(character)

    def plain(self, character: str) -> None:
        """Preserve interior whitespace and quotes after unquoted text begins."""
        if character == "\n":
            self.done = True
        elif character == "\\":
            self.escaped()
        else:
            self.append(character, trim=character in _ENVIRONMENT_BLANK)

    def quoted(self, character: str) -> None:
        """Preserve quoted multiline content and the documented double escapes."""
        if character == self.mode:
            self.mode = "leading"
        elif character == "\\" and self.mode == '"':
            self.escaped(double_quoted=True)
        else:
            self.append(character)

    def read(self) -> tuple[str, int]:
        """Return the decoded value and the next physical-record position."""
        while self.position < len(self.text) and not self.done:
            character = self.text[self.position]
            self.position += 1
            if self.mode == "leading":
                self.leading(character)
            elif self.mode == "plain":
                self.plain(character)
            else:
                self.quoted(character)
        end = self.trailing if self.trailing is not None else len(self.output)
        return "".join(self.output[:end]), self.position


def _environment_text(path: Path) -> str:
    """Validate UTF-8 scalar content while retaining literal carriage returns."""
    with path.open(encoding="utf-8", newline="") as stream:
        text = stream.read()
    for character in text:
        code = ord(character)
        if (
            code in (0, 0xFEFF)
            or _SURROGATE_START <= code <= _SURROGATE_END
            or _NONCHARACTER_START <= code <= _NONCHARACTER_END
            or code & 0xFFFF in (0xFFFE, 0xFFFF)
        ):
            message = "environment_invalid_character"
            raise ValueError(message)
    return text


def read_environment(path: Path) -> dict[str, str]:
    """Read documented systemd EnvironmentFile syntax without executing it."""
    text = _environment_text(path)
    values: dict[str, str] = {}
    position = 0
    while position < len(text):
        newline = text.find("\n", position)
        end = len(text) if newline < 0 else newline
        header = text[position:end].lstrip(_ENVIRONMENT_BLANK)
        separator = text.find("=", position, end)
        if not header or header.startswith(("#", ";")) or separator < 0:
            position = end + 1
            continue
        key = text[position:separator].strip(_ENVIRONMENT_BLANK)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            message = "environment_invalid_name"
            raise ValueError(message)
        values[key], position = _EnvironmentValue(text, separator + 1).read()
    return values


def kodi_rpc(environment: dict[str, str]) -> RPC:
    """Create an authenticated HTTP(S) client that never follows redirects."""
    address = urlsplit(
        environment.get("KODI_JSONRPC_URL", "http://127.0.0.1:8080/jsonrpc")
    )
    if address.scheme not in {"http", "https"} or not address.hostname:
        message = "kodi_history_url_invalid"
        raise MediaError(message)
    credentials = (
        environment.get("KODI_USERNAME", "kodi")
        + ":"
        + environment.get("KODI_PASSWORD", "")
    ).encode()
    authorization = "Basic " + base64.b64encode(credentials).decode()
    connection_type = (
        http.client.HTTPSConnection
        if address.scheme == "https"
        else http.client.HTTPConnection
    )
    path = (address.path or "/") + ("?" + address.query if address.query else "")

    def request(method: str, params: JsonObject) -> Any:
        data = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "ha-media-history",
                "method": method,
                "params": params,
            }
        ).encode()
        connection = connection_type(address.hostname, address.port, timeout=5)
        try:
            connection.request(
                "POST",
                path,
                body=data,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": authorization,
                },
            )
            response = connection.getresponse()
            if response.status != HTTPStatus.OK:
                message = "kodi_history_http_failed"
                raise MediaError(message)
            result = json.load(response)
        finally:
            connection.close()
        if "error" in result:
            message = "kodi_history_rpc_failed"
            raise MediaError(message)
        return result["result"]

    return request


_FILE_HISTORY_SELECT = (
    "SELECT p.strPath || f.strFilename, COALESCE(f.playCount,0), f.lastPlayed, "
    "(SELECT b.timeInSeconds FROM bookmark b WHERE b.idFile=f.idFile "
    "AND b.type=1 ORDER BY b.idBookmark DESC LIMIT 1), "
    "(SELECT b.totalTimeInSeconds FROM bookmark b WHERE b.idFile=f.idFile "
    "AND b.type=1 ORDER BY b.idBookmark DESC LIMIT 1) "
    "FROM files f JOIN path p ON p.idPath=f.idPath "
)

_POSITIVE_FILE_HISTORY = (
    "SELECT p.strPath || f.strFilename, COALESCE(f.playCount,0), f.lastPlayed, "
    "(SELECT b.timeInSeconds FROM bookmark b WHERE b.idFile=f.idFile "
    "AND b.type=1 ORDER BY b.idBookmark DESC LIMIT 1), "
    "(SELECT b.totalTimeInSeconds FROM bookmark b WHERE b.idFile=f.idFile "
    "AND b.type=1 ORDER BY b.idBookmark DESC LIMIT 1) "
    "FROM files f JOIN path p ON p.idPath=f.idPath "
    "WHERE (COALESCE(f.playCount,0)>0 OR EXISTS "
    "(SELECT 1 FROM bookmark b WHERE b.idFile=f.idFile AND b.type=1))"
)


def _snapshot_rows(
    connection: sqlite3.Connection, known_paths: Collection[str]
) -> list[Any]:
    positive = connection.execute(_POSITIVE_FILE_HISTORY).fetchall()
    rows = {row[0]: row for row in positive}
    paths = sorted({path for path in known_paths if local_history_path(path)})
    for start in range(0, len(paths), 256):
        selected = paths[start : start + 256]
        placeholders = ",".join("?" for _path in selected)
        current = connection.execute(
            _FILE_HISTORY_SELECT
            + "WHERE p.strPath || f.strFilename IN ("
            + placeholders
            + ")",
            selected,
        ).fetchall()
        rows.update((row[0], row) for row in current)
    return list(rows.values())


def native_file_snapshot(
    database: Path, checkpoint_dir: Path, *, known_paths: Collection[str] = ()
) -> Any:
    """Read a consistent private copy; the native database is opened read-only."""
    checkpoint_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix="kodi-file-history-", suffix=".db", dir=checkpoint_dir
    )
    os.close(descriptor)
    checkpoint = Path(name)
    source = target = None
    deadline = time.monotonic() + 20

    def bounded_backup(_status: Any, _remaining: Any, _total: float) -> None:
        """Bound the duration of a native read-only backup."""
        if time.monotonic() > deadline:
            msg = "native_history_snapshot_timeout"
            raise MediaError(msg)

    try:
        source = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        target = sqlite3.connect(checkpoint)
        source.backup(target, pages=128, progress=bounded_backup, sleep=0.05)
        rows = _snapshot_rows(target, known_paths)
    except Exception:
        checkpoint.unlink(missing_ok=True)
        raise
    finally:
        if target is not None:
            target.close()
        if source is not None:
            source.close()
    return rows, checkpoint


def local_history_path(value: Any) -> bool:
    """Accept only absolute local video paths for native detail reads."""
    return (
        isinstance(value, str)
        and value.startswith("/")
        and not value.startswith("//")
        and "://" not in value
        and "\x00" not in value
        and Path(value).suffix.lower() in VIDEO_SUFFIXES
    )


def _history_timestamp(value: Any) -> datetime | None:
    """Validate a native timestamp before treating it as a newer observation."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


def _known_native_resume(resume: JsonObject) -> bool:
    """Distinguish an explicit zero position from empty/default missing details."""
    position, total = resume.get("position"), resume.get("total")
    return (
        type(position) in (int, float)
        and type(total) in (int, float)
        and math.isfinite(position)
        and math.isfinite(total)
        and 0 <= position <= total
        and total > 0
    )


def _explicit_native_reset(details: JsonObject) -> bool:
    resume = details.get("resume")
    if not isinstance(resume, dict):
        return False
    position, total = resume.get("position"), resume.get("total")
    timestamp = details.get("lastplayed")
    return (
        type(details.get("playcount")) is int
        and details["playcount"] == 0
        and type(position) in (int, float)
        and position == 0
        and type(total) in (int, float)
        and math.isfinite(total)
        and total >= 0
        and isinstance(timestamp, str)
        and (not timestamp or _history_timestamp(timestamp) is not None)
    )


def file_history_row(snapshot: Any, details: JsonObject) -> JsonObject:
    """Apply validated current native resets, preserving unavailable-file history."""
    file, _count, _lastplayed, _position, _total = snapshot
    if _explicit_native_reset(details):
        return {
            "file": file,
            "playcount": 0,
            "lastplayed": details["lastplayed"],
            "resume": dict(details["resume"]),
            "_native_history_reset": True,
        }
    return _snapshot_or_native_progress(snapshot, details)


def _snapshot_or_native_progress(snapshot: Any, details: JsonObject) -> JsonObject:
    file, count, lastplayed, position, total = snapshot
    native_count = details.get("playcount")
    count_known = type(native_count) is int and native_count >= 0
    native_count = native_count if count_known else 0
    native_resume = details.get("resume") or {}
    if not isinstance(native_resume, dict):
        native_resume = {}
    native_time = _history_timestamp(details.get("lastplayed"))
    saved_time = _history_timestamp(lastplayed)
    newer = (
        count_known
        and native_time is not None
        and (saved_time is None or native_time > saved_time)
    )
    if newer or native_count > count:
        count = native_count
        position = native_resume.get("position", 0)
        total = native_resume.get("total", total)
        if newer:
            lastplayed = details["lastplayed"]
    elif count_known and native_count == count and _known_native_resume(native_resume):
        position = native_resume["position"]
        total = native_resume["total"]
    return {
        "file": file,
        "playcount": count,
        "lastplayed": lastplayed or "",
        "resume": {"position": position or 0, "total": total or 0},
    }


def _known_native_paths(controller: MediaController) -> set[str]:
    with controller.catalog.lock:
        legacy = {
            asset["source_path"]
            for item in controller.catalog.state["items"].values()
            for asset in item.get("assets", {}).values()
            if asset.get("legacy")
            and not asset.get("superseded_by")
            and not asset.get("superseded_asset_id")
            and local_history_path(asset.get("source_path"))
        }
        observed = {
            observation["file"]
            for item in controller.catalog.state["items"].values()
            for key, observation in item.get("native_observations", {}).items()
            if key.startswith("file:") and local_history_path(observation.get("file"))
        }
        return legacy | observed


def import_native_files(
    controller: MediaController,
    database: Path,
    checkpoint_dir: Path,
    *,
    covered_paths: Collection[str] = (),
) -> JsonObject:
    """Preserve uncatalogued file history using a private read-only snapshot."""
    covered_paths = set(covered_paths)
    known_paths = _known_native_paths(controller) - covered_paths
    snapshots, checkpoint = native_file_snapshot(
        database, checkpoint_dir, known_paths=known_paths
    )
    rows, skipped, unavailable, covered = [], 0, 0, 0
    for snapshot in snapshots:
        if snapshot[0] in covered_paths:
            covered += 1
            continue
        if not local_history_path(snapshot[0]):
            skipped += 1
            continue
        try:
            details = controller.rpc(
                "Files.GetFileDetails",
                {
                    "file": snapshot[0],
                    "media": "video",
                    "properties": ["playcount", "lastplayed", "resume"],
                },
            ).get("filedetails", {})
        except (RuntimeError, OSError, KeyError, ValueError):
            details = {}
            unavailable += 1
        row = file_history_row(snapshot, details)
        if snapshot[0] in known_paths and _explicit_native_reset(row):
            # A current complete SQLite observation remains authoritative offline.
            row["_native_history_reset"] = True
        rows.append(row)
    counts = controller.import_file_history(rows)
    return {
        **counts,
        "covered_by_rpc": covered,
        "skipped_paths": skipped,
        "rpc_unavailable": unavailable,
        "checkpoint": str(checkpoint),
    }


def import_existing_history(
    controller: MediaController,
    database: Path | None,
    checkpoint_dir: Path,
) -> JsonObject:
    """Exclude only files successfully covered by this RPC enumeration."""
    covered_paths: set[str] = set()
    original_rpc = controller.rpc

    def tracked_rpc(method: str, params: JsonObject) -> Any:
        result = original_rpc(method, params)
        field = {
            "VideoLibrary.GetMovies": "movies",
            "VideoLibrary.GetEpisodes": "episodes",
        }.get(method)
        if field is not None:
            covered_paths.update(
                row["file"]
                for row in result.get(field, [])
                if isinstance(row.get("file"), str) and row["file"]
            )
        return result

    controller.rpc = tracked_rpc
    try:
        counts = controller.import_library(restore=False)
    finally:
        controller.rpc = original_rpc
    if database is not None:
        counts["direct_files"] = import_native_files(
            controller, database, checkpoint_dir, covered_paths=covered_paths
        )
    return counts


def arguments() -> argparse.Namespace:
    """Parse explicit import paths and checkpoint options."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path.home() / ".config/ha-host-actions/kodi.env",
    )
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--native-db", type=Path)
    parser.add_argument("--checkpoint-dir", type=Path)
    return parser.parse_args()


def main() -> int:
    """Import native history and print a sanitized completion receipt."""
    args = arguments()
    os.umask(0o077)
    directory = Path(tempfile.mkdtemp(prefix="ha-kodi-history-", dir="/tmp"))
    log_path = directory / "import.jsonl"

    def audit(stage: str, **fields: Any) -> None:
        """Record a sanitized command-line import event."""
        row = {"at": datetime.now(UTC).isoformat(), "stage": stage, **fields}
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=True) + "\n")
        sys.stdout.write(json.dumps(row, ensure_ascii=True) + "\n")
        sys.stdout.flush()

    audit("started", log_path=str(log_path), mode="read_native_history")
    try:
        env = {**os.environ, **read_environment(args.env_file)}
        state = args.state_dir or Path(
            env.get(
                "KODI_MEDIA_STATE_DIR", str(Path.home() / ".local/state/ha-kodi-media")
            )
        )
        with CatalogWriterLease(state) as lease:
            catalog = MediaCatalog(
                state,
                Path(env.get("KODI_LIBRARY_DIR", str(Path.home() / "KodiLibrary"))),
                Path(
                    env.get(
                        "TRANSMISSION_TORRENT_DIR",
                        str(Path.home() / ".config/transmission-daemon/torrents"),
                    )
                ),
            )
            rpc = kodi_rpc(env)
            # This probe and import use only read APIs. No service start, playback,
            # Scan, CleanLibrary, SetDetails or transmission changes occur here.
            rpc("Application.GetProperties", {"properties": ["name", "version"]})
            controller = MediaController(
                catalog,
                MediaServices(rpc, None, None, lambda: True, audit),
                writer_lease=lease,
            )
            counts = import_existing_history(
                controller, args.native_db, args.checkpoint_dir or state / "checkpoints"
            )
            audit(
                "completed",
                status="imported",
                counts=counts,
                state_dir=str(state),
                log_path=str(log_path),
            )
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        LookupError,
        sqlite3.Error,
        http.client.HTTPException,
    ) as exc:
        audit(
            "failed",
            error_class=type(exc).__name__,
            error="catalog_in_use"
            if isinstance(exc, CatalogInUseError)
            else "import_failed",
            log_path=str(log_path),
        )
        return 1
    else:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
