#!/usr/bin/env python3
# Copyright (c) 2026
# ruff: noqa: T201, S603
# CLI JSON output; fixed native commands, no shell invocation.
"""
Shared bot archives: compression, then age AND combined-volume retention.

Logrotate owns active PM2 rotation. Only closed timestamped files are compressed.
Unknown archive age starts at first observation. No paths follow symlinks.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import fnmatch
import gzip
import hashlib
import json
import logging
import os
import re
import selectors
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import zlib
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

KIB = 1024
MAX_DIRECTORY_DEPTH = 32
DAY = 86400
PROC = Path("/proc")
JOURNALCTL = "/usr/bin/journalctl"
DOCKER = "/usr/bin/docker"
LOG = logging.getLogger("bot-log-retention")
STAMP = re.compile(r"(?:20\d{2}[-_]\d{2}[-_]\d{2}|\.log[-.]20\d{6}|\.log\.\d+)")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def human_bytes(value: int) -> str:
    """Format exact bytes without rounding small values to zero megabytes."""
    if value < KIB:
        return f"{value} B"
    number = float(value)
    for unit in ("KiB", "MiB", "GiB"):
        number /= 1024
        if number < KIB:
            return f"{number:.2f} {unit}"
    return f"{number / KIB:.2f} TiB"


@contextmanager
def directory(path: str | Path) -> Iterator[int]:
    """Pin an absolute directory, refusing every symlink component."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        msg = f"not an absolute safe path: {path}"
        raise ValueError(msg)
    fd = os.open("/", DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            nxt = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
        yield fd
    finally:
        os.close(fd)


def identity(info: os.stat_result) -> list[int]:
    """Capture every file attribute that invalidates a prior observation."""
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def open_inodes() -> set[tuple[int, int]]:
    """Permissions errors stop mutation; a process exiting is harmless."""
    result = set()
    for process in PROC.iterdir():
        if not process.name.isdigit() or int(process.name) == os.getpid():
            continue
        try:
            for descriptor in (process / "fd").iterdir():
                try:
                    info = descriptor.stat()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                if stat.S_ISREG(info.st_mode):
                    result.add((info.st_dev, info.st_ino))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return result


def private_directory(path: str | Path) -> None:
    """Create a private directory while refusing foreign ownership."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    with directory(path) as fd:
        if os.fstat(fd).st_uid != os.geteuid():
            msg = f"state/archive directory has another owner: {path}"
            raise ValueError(msg)
        os.fchmod(fd, 0o700)


def write_json(path: Path, value: dict) -> None:
    """Durable state replacement inside an already private directory."""
    path = Path(path)
    with directory(path.parent) as parent:
        name = f".{path.name}.{uuid.uuid4().hex}.tmp"
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            with os.fdopen(fd, "w") as output:
                json.dump(value, output, sort_keys=True)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=parent)


def read_state(path: Path) -> dict:
    """Read durable metadata and reject an invalid existing state file."""
    try:
        with directory(path.parent) as parent:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
            with os.fdopen(fd) as source:
                result = json.load(source)
    except FileNotFoundError:
        return {"version": 1, "archives": {}, "collectors": {}}
    if result.get("version") != 1 or not isinstance(result.get("archives"), dict):
        msg = "invalid state; refusing to invent archive ages"
        raise ValueError(msg)
    return result


def scan_root(root: dict) -> list[dict]:
    """No links or directory removal. Preserve newest and named failure evidence."""
    path = Path(root["path"])
    entries = []
    patterns = root.get(
        "include_patterns",
        ["*.log", "*.log.*", "*.log-*", "*.jsonl", "*.jsonl.gz", "*.json.gz"],
    )

    def visit(fd: int, relative: Path, depth: int) -> None:
        if depth > MAX_DIRECTORY_DEPTH:
            msg = f"log tree exceeds 32 levels: {path}"
            raise ValueError(msg)
        for name in sorted(os.listdir(fd)):
            if name.startswith("."):
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                rel = relative / name
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(name, DIR_FLAGS, dir_fd=fd)
                    try:
                        visit(child, rel, depth + 1)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    compressed = name.endswith(".gz")
                    plain = ".log" in name or name.endswith((".jsonl", ".txt"))
                    if (compressed or plain) and any(
                        fnmatch.fnmatchcase(name, pattern) for pattern in patterns
                    ):
                        entries.append(
                            {
                                "path": path / rel,
                                "info": info,
                                "compressed": compressed,
                                "group": rel.parts[0] if len(rel.parts) > 1 else "",
                                "root": root["id"],
                                "protected": False,
                            }
                        )
            except (FileNotFoundError, NotADirectoryError):
                continue

    try:
        with directory(path) as fd:
            visit(fd, Path(), 0)
    except FileNotFoundError:
        return []
    groups = {}
    for entry in entries:
        if entry["group"]:
            groups[entry["group"]] = max(
                groups.get(entry["group"], 0), entry["info"].st_mtime
            )
    latest = set(
        sorted(groups, key=groups.get, reverse=True)[
            : int(root.get("protect_newest_groups", 0))
        ]
    )
    for entry in entries:
        group = entry["group"]
        entry["protected"] = (
            group == "active"
            or root.get("protect_all", False)
            or group in latest
            or bool(re.search(r"fail|error", group, re.IGNORECASE))
        )
    return entries


def checked_file(entry: dict) -> tuple[Any, int, int]:
    """Caller closes the returned file and parent descriptors."""
    path = entry["path"]
    context = directory(path.parent)
    parent = context.__enter__()
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        info = os.fstat(fd)
        if identity(info) != identity(entry["info"]) or info.st_nlink != 1:
            os.close(fd)
            msg = f"file changed since scan: {path}"
            raise ValueError(msg)  # noqa: TRY301 - close the pinned parent on failure
    except BaseException:
        context.__exit__(*sys.exc_info())
        raise
    return context, parent, fd


def still_closed(entry: dict, parent: int) -> bool:
    """Recheck identity and open descriptors immediately before mutation."""
    current = os.stat(entry["path"].name, dir_fd=parent, follow_symlinks=False)
    return (
        identity(current) == identity(entry["info"])
        and current.st_nlink == 1
        and (current.st_dev, current.st_ino) not in open_inodes()
    )


def valid_gzip(fd: int) -> str:
    """Verify the gzip checksum and return the decompressed SHA-256."""
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    with (
        os.fdopen(os.dup(fd), "rb") as raw,
        gzip.GzipFile(fileobj=raw, mode="rb") as stream,
    ):
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def compress(entry: dict) -> int | None:
    """Fsync and CRC-check the archive before removing its unchanged source."""
    path = entry["path"]
    context, parent, source_fd = checked_file(entry)
    temp = f".bot-log-{uuid.uuid4().hex}.tmp"
    dest = path.name + ".gz"
    try:
        if not still_closed(entry, parent):
            return None
        out_fd = os.open(
            temp,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            with (
                os.fdopen(os.dup(source_fd), "rb") as source,
                os.fdopen(os.dup(out_fd), "wb") as raw,
            ):
                digest = hashlib.sha256()
                with gzip.GzipFile(
                    filename="", mode="wb", fileobj=raw, mtime=0
                ) as packed:
                    while chunk := source.read(1024 * 1024):
                        digest.update(chunk)
                        packed.write(chunk)
                raw.flush()
                os.fsync(raw.fileno())
            if valid_gzip(out_fd) != digest.hexdigest():
                msg = "compressed content differs from source"
                raise ValueError(msg)
            if not still_closed(entry, parent):
                return None
            info = entry["info"]
            if os.geteuid() == 0:
                os.fchown(out_fd, info.st_uid, info.st_gid)
            os.utime(out_fd, ns=(info.st_atime_ns, info.st_mtime_ns))
            # link refuses an existing destination; no archive is overwritten.
            os.link(
                temp, dest, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False
            )
            os.unlink(temp, dir_fd=parent)
            os.fsync(parent)
            if not still_closed(entry, parent):
                return None  # preserve both copies if a writer appeared
            os.unlink(path.name, dir_fd=parent)
            os.fsync(parent)
            return os.fstat(out_fd).st_size
        finally:
            os.close(out_fd)
    finally:
        os.close(source_fd)
        with suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=parent)
        context.__exit__(None, None, None)


def remove_archive(entry: dict) -> bool:
    """Remove only a verified unchanged closed archive."""
    context, parent, fd = checked_file(entry)
    try:
        valid_gzip(fd)
        if not still_closed(entry, parent):
            return False
        os.unlink(entry["path"].name, dir_fd=parent)
        os.fsync(parent)
        return True
    finally:
        os.close(fd)
        context.__exit__(None, None, None)


def validate_config(config: dict) -> None:
    """Reject overlapping roots and invalid retention protections."""
    if config.get("version") != 1 or config.get("managed_by") != "bot-log-retention":
        msg = "unsupported shared retention configuration"
        raise ValueError(msg)
    for key in ("archive_dir", "state_dir"):
        value = Path(config[key])
        if not value.is_absolute() or value == Path("/") or ".." in value.parts:
            msg = f"unsafe {key}"
            raise ValueError(msg)
    budget, target = config["archive_budget_bytes"], config["archive_target_bytes"]
    if (
        not isinstance(budget, int)
        or not isinstance(target, int)
        or not 0 < target <= budget
    ):
        msg = "archive target must be positive and no larger than budget"
        raise ValueError(msg)
    if config["min_age_days"] < 1 or config["compress_after_hours"] < 1:
        msg = "age protections must be positive"
        raise ValueError(msg)
    paths = [Path(root["path"]) for root in config["roots"]] + [
        Path(config["archive_dir"])
    ]
    for index, path in enumerate(paths):
        if not path.is_absolute() or path == Path("/") or ".." in path.parts:
            msg = f"unsafe log root: {path}"
            raise ValueError(msg)
        for other in paths[:index]:
            if path == other or path in other.parents or other in path.parents:
                msg = "log roots must not overlap"
                raise ValueError(msg)


def run_policy(config: dict, *, now: float | None = None, apply: bool = False) -> dict:  # noqa: PLR0912, PLR0915
    # Keep the archive scan and its mutation decisions in one explicit transaction.
    """Compress closed logs and enforce the shared age-and-volume policy."""
    validate_config(config)
    now = time.time() if now is None else now
    state_dir = Path(config["state_dir"])
    if apply:
        private_directory(state_dir)
        private_directory(config["archive_dir"])
    state_path = state_dir / "state.json"
    state = read_state(state_path)
    roots = config["roots"] + [
        {"id": "collected-streams", "path": config["archive_dir"]}
    ]
    result = {
        "apply": apply,
        "archive_bytes_before": 0,
        "archive_bytes_after": 0,
        "compressed_files": 0,
        "compression_input_bytes": 0,
        "compression_output_bytes": 0,
        "deleted_files": 0,
        "deleted_archive_bytes": 0,
        "deleted_allocated_bytes": 0,
        "would_compress_files": 0,
        "would_delete_files": 0,
        "protected_files": 0,
        "unknown_age_archives": 0,
        "errors": [],
        "roots": [],
    }
    opened = open_inodes()
    entries = []
    for root in roots:
        found = scan_root(root)
        entries.extend(found)
        result["roots"].append(
            {"id": root["id"], "path": root["path"], "files": len(found)}
        )
    for entry in entries:
        info = entry["info"]
        if entry["compressed"]:
            continue
        if (
            entry["protected"]
            or (info.st_dev, info.st_ino) in opened
            or now - info.st_mtime < config["compress_after_hours"] * 3600
            or not STAMP.search(entry["path"].name)
        ):
            continue
        result["would_compress_files"] += 1
        if apply:
            try:
                packed_size = compress(entry)
                if packed_size is not None:
                    result["compressed_files"] += 1
                    result["compression_input_bytes"] += info.st_size
                    result["compression_output_bytes"] += packed_size
            except (OSError, ValueError, EOFError, zlib.error) as error:
                result["errors"].append(
                    f"compression {entry['path']}: {type(error).__name__}"
                )
    archives = [
        entry for root in roots for entry in scan_root(root) if entry["compressed"]
    ]
    logical_remaining = sum(entry["info"].st_size for entry in archives)
    total = sum(entry["info"].st_blocks * 512 for entry in archives)
    result["archive_bytes_before"] = logical_remaining
    result["archive_allocated_bytes_before"] = total
    next_observations, eligible = {}, []
    for entry in archives:
        info = entry["info"]
        key = str(entry["path"])
        prior = state["archives"].get(key, {})
        known = prior.get("identity") == identity(info)
        first_seen = prior.get("first_seen", now) if known else now
        next_observations[key] = {"identity": identity(info), "first_seen": first_seen}
        if not known:
            result["unknown_age_archives"] += 1
        protected = (
            entry["protected"]
            or (info.st_dev, info.st_ino) in opened
            or not known
            or now - max(first_seen, info.st_mtime) < config["min_age_days"] * DAY
        )
        if protected:
            result["protected_files"] += 1
        else:
            eligible.append(entry)
    result["eligible_archive_bytes"] = sum(e["info"].st_size for e in eligible)
    result["protected_archive_bytes"] = (
        logical_remaining - result["eligible_archive_bytes"]
    )
    result["eligible_allocated_bytes"] = sum(
        e["info"].st_blocks * 512 for e in eligible
    )
    result["protected_allocated_bytes"] = total - result["eligible_allocated_bytes"]
    # One volume trigger across ALL roots; never count, per-file size or free disk.
    if total > config["archive_budget_bytes"]:
        for entry in sorted(
            eligible, key=lambda item: (item["info"].st_mtime, str(item["path"]))
        ):
            if total <= config["archive_target_bytes"]:
                break
            result["would_delete_files"] += 1
            if apply:
                try:
                    removed = remove_archive(entry)
                except (
                    OSError,
                    ValueError,
                    EOFError,
                    gzip.BadGzipFile,
                    zlib.error,
                ) as error:
                    result["errors"].append(
                        f"retention {entry['path']}: {type(error).__name__}"
                    )
                    removed = False
                if not removed:
                    continue
                next_observations.pop(str(entry["path"]), None)
                result["deleted_files"] += 1
                result["deleted_archive_bytes"] += entry["info"].st_size
                result["deleted_allocated_bytes"] += entry["info"].st_blocks * 512
            total -= entry["info"].st_blocks * 512
            logical_remaining -= entry["info"].st_size
    result["projected_archive_bytes_after"] = logical_remaining
    result["archive_bytes_after"] = (
        logical_remaining if apply else result["archive_bytes_before"]
    )
    result["projected_allocated_bytes_after"] = total
    result["archive_allocated_bytes_after"] = (
        total if apply else result["archive_allocated_bytes_before"]
    )
    result["retention_status"] = (
        "within_budget"
        if result["archive_allocated_bytes_before"] <= config["archive_budget_bytes"]
        else "pruned_to_target"
        if total <= config["archive_target_bytes"]
        else "blocked_by_errors_or_protection"
        if result["errors"]
        else "blocked_by_protected_archives"
    )
    if apply:
        state["archives"] = next_observations
        write_json(state_path, state)
    return result


def repair_partial_tail(fd: int) -> int:
    """Discard only an incomplete uncommitted line before replaying its checkpoint."""
    size = os.fstat(fd).st_size
    if not size or os.pread(fd, 1, size - 1) == b"\n":
        return size
    offset = size
    boundary = 0
    while offset:
        start = max(0, offset - 65536)
        chunk = os.pread(fd, offset - start, start)
        newline = chunk.rfind(b"\n")
        if newline >= 0:
            boundary = start + newline + 1
            break
        offset = start
    os.ftruncate(fd, boundary)
    os.fsync(fd)
    LOG.warning(
        "recovered incomplete uncommitted tail bytes=%d; native checkpoint will replay",
        size - boundary,
    )
    return boundary


def seal_batch(config: dict, key: str, payload: bytes, position: dict) -> str:  # noqa: PLR0915
    # File publication, durability and checkpoint order stay visible together.
    """
    Append and fsync a private active stream before advancing its checkpoint.

    A crash between append and checkpoint may replay a bounded batch. Journal
    cursors and Docker event identifiers allow consumers to identify duplicates.
    Active streams rotate daily or at 32 MiB; retention compresses closed files.
    """
    source_id = re.sub(r"[^A-Za-z0-9_.-]", "-", key)
    archive = Path(config["archive_dir"])
    active = archive / "active"
    private_directory(active)
    name = source_id + ".jsonl"
    with directory(active) as parent:
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            info = None
        if info is not None:
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
            ):
                msg = "active stream is not a private single-link regular file"
                raise ValueError(msg)
            repair_fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=parent)
            try:
                repaired_size = repair_partial_tail(repair_fd)
            finally:
                os.close(repair_fd)
            old_day = time.strftime("%Y-%m-%d", time.gmtime(info.st_mtime))
            today = time.strftime("%Y-%m-%d", time.gmtime())
            if old_day != today or repaired_size + len(payload) > 32 * 1024 * 1024:
                closed = (
                    source_id
                    + "_"
                    + time.strftime("%Y-%m-%d_%H-%M-%S", time.gmtime())
                    + "_"
                    + uuid.uuid4().hex
                    + ".jsonl"
                )
                with directory(archive) as archive_fd:
                    # Both directories are private and this process holds follow.lock.
                    # A fresh UUID gives rename an unused destination.
                    os.rename(name, closed, src_dir_fd=parent, dst_dir_fd=archive_fd)
                    os.fsync(archive_fd)
                    os.fsync(parent)
        fd = os.open(
            name,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            info = os.fstat(fd)
            if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
                msg = "active stream changed while opening"
                raise ValueError(msg)
            original_size = info.st_size
            try:
                view = memoryview(payload)
                while view:
                    written = os.write(fd, view)
                    if not written:
                        msg = "short active stream write"
                        raise OSError(msg)  # noqa: TRY301 - rollback any partial append
                    view = view[written:]
                os.fsync(fd)
                os.fsync(parent)
            except BaseException:
                os.ftruncate(fd, original_size)
                os.fsync(fd)
                raise
        finally:
            os.close(fd)
    state_path = Path(config["state_dir"]) / "collector-state.json"
    state = read_state(state_path)
    state.setdefault("collectors", {})[key] = dict(position, last_success=time.time())
    write_json(state_path, state)
    return str(active / name)


def follow_record(
    kind: str, name: str, line: bytes, position: dict, replay: dict
) -> bytes | None:
    """Keep exact native evidence; Docker envelopes are real JSON Lines too."""
    if kind == "journal":
        record = json.loads(line)
        position["cursor"] = record["__CURSOR"]
        position["realtime_us"] = record["__REALTIME_TIMESTAMP"]
        return line
    stamp, separator, body = line.partition(b" ")
    if not separator or not re.fullmatch(
        rb"20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", stamp
    ):
        msg = "Docker follower returned an unframed record"
        raise RuntimeError(msg)
    timestamp = stamp.decode("ascii")
    digest = hashlib.sha256(line).hexdigest()
    if timestamp == replay.get("timestamp"):
        counts = replay.get("boundary_counts", {})
        if counts.get(digest, 0):
            counts[digest] -= 1
            return None
    else:
        if any(replay.get("boundary_counts", {}).values()):
            position["history_status"] = "gap_native_boundary_missing"
            LOG.warning(
                "source=docker:%s history=gap_native_boundary_missing; "
                "saved native boundary is no longer available",
                name,
            )
        replay.clear()
    if timestamp != position.get("timestamp"):
        position["timestamp"] = timestamp
        position["boundary_counts"] = {}
    counts = position.setdefault("boundary_counts", {})
    counts[digest] = counts.get(digest, 0) + 1
    sequence = counts[digest]
    event_key = (
        str(position.get("container_id", name))
        + ":"
        + timestamp
        + ":"
        + digest
        + ":"
        + str(sequence)
    )
    envelope = {
        "source": "docker",
        "container": name,
        "container_id": position.get("container_id"),
        "timestamp": timestamp,
        "event_id": hashlib.sha256(event_key.encode()).hexdigest(),
    }
    try:
        envelope["raw_line"] = line.decode("utf-8")
        envelope["message"] = body.decode("utf-8").removesuffix("\n")
    except UnicodeDecodeError:
        envelope["raw_base64"] = base64.b64encode(line).decode("ascii")
    return (
        json.dumps(envelope, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode()


def journal_cursor_present(unit: str, cursor: str) -> bool:
    """Check whether the exact saved cursor remains in the native journal."""
    command = [
        JOURNALCTL,
        "--unit",
        unit,
        "--cursor",
        cursor,
        "--lines=1",
        "--output=json",
        "--all",
        "--no-pager",
    ]
    completed = subprocess.run(command, capture_output=True, timeout=15, check=False)
    if completed.returncode:
        return False
    try:
        return any(
            json.loads(line).get("__CURSOR") == cursor
            for line in completed.stdout.splitlines()
            if line
        )
    except (ValueError, AttributeError):
        return False


def start_follower(config: dict, kind: str, name: str) -> dict:
    """Start one native follower from its last durable checkpoint."""
    state = read_state(Path(config["state_dir"]) / "collector-state.json")
    key = kind + ":" + name
    previous = state.get("collectors", {}).get(key, {})
    position = json.loads(json.dumps(previous))
    history = "checkpointed" if previous else "bootstrap_available_history_only"
    if kind == "journal":
        command = [
            JOURNALCTL,
            "--unit",
            name,
            "--follow",
            "--no-tail",
            "--output=json",
            "--all",
            "--no-pager",
        ]
        cursor = previous.get("cursor")
        if cursor and journal_cursor_present(name, cursor):
            command += ["--after-cursor", cursor]
        elif cursor:
            history = "gap_native_cursor_missing"
            command += ["--since", "@" + str(int(previous["realtime_us"]) // 1_000_000)]
        else:
            command += ["--since", "@0"]
        # Ownership transfers to the follower and close_follower closes this handle.
        error_output = tempfile.TemporaryFile()  # noqa: SIM115
    else:
        inspected = subprocess.run(
            [DOCKER, "inspect", "--format", "{{.Id}}", name],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        container_id = inspected.stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{64}", container_id):
            msg = "invalid native container identity"
            raise RuntimeError(msg)
        command = [DOCKER, "logs", "--follow", "--timestamps", name]
        if previous.get("container_id") == container_id and previous.get("timestamp"):
            command += ["--since", previous["timestamp"]]
        elif previous:
            history = "gap_container_replaced"
            position = {}
        position["container_id"] = container_id
        error_output = None
    position["history_status"] = history
    if history != "checkpointed":
        LOG.warning(
            "source=%s history=%s; coverage starts with available native records",
            key,
            history,
        )
    child = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=error_output if error_output is not None else subprocess.STDOUT,
    )
    return {
        "key": key,
        "kind": kind,
        "name": name,
        "child": child,
        "stderr": error_output,
        "position": position,
        "replay": json.loads(json.dumps(previous))
        if history != "gap_container_replaced"
        else {},
        "pending": b"",
        "batch": bytearray(),
        "records": 0,
        "flush_at": time.monotonic() + config.get("flush_seconds", 30),
    }


def close_follower(source: dict) -> None:
    """Reap a native child and close every descriptor owned by its source."""
    child = source["child"]
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
    child.stdout.close()
    if source["stderr"] is not None:
        source["stderr"].close()


def follow_streams(config: dict) -> None:  # noqa: PLR0912, PLR0915
    # One event loop owns all child descriptors and flushes before closing them.
    """Native event streams with timed batch flushes; reconnect only after exits."""
    private_directory(config["state_dir"])
    private_directory(config["archive_dir"])
    sources = [("journal", name) for name in config.get("journal_units", [])]
    sources += [("docker", name) for name in config.get("docker_containers", [])]
    if not sources:
        msg = "no native sources configured"
        raise ValueError(msg)
    pending_starts = {item: time.monotonic() for item in sources}
    backoff = dict.fromkeys(sources, 5)
    active = {}
    stopping = False

    def stop(_signal: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    def flush(source: dict) -> None:
        if not source["batch"]:
            return
        path = seal_batch(
            config, source["key"], bytes(source["batch"]), source["position"]
        )
        LOG.info(
            "archived source=%s records=%d bytes=%d path=%s",
            source["key"],
            source["records"],
            len(source["batch"]),
            path,
        )
        source["batch"].clear()
        source["records"] = 0
        source["flush_at"] = time.monotonic() + config.get("flush_seconds", 30)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with selectors.DefaultSelector() as selector:
        try:
            while not stopping:
                now = time.monotonic()
                for item, when in list(pending_starts.items()):
                    if when > now:
                        continue
                    try:
                        source = start_follower(config, *item)
                        active[item] = source
                        selector.register(
                            source["child"].stdout, selectors.EVENT_READ, source
                        )
                        del pending_starts[item]
                    except (
                        OSError,
                        ValueError,
                        RuntimeError,
                        subprocess.SubprocessError,
                    ) as error:
                        LOG.error(  # noqa: TRY400 - never expose native stderr
                            "source=%s:%s reconnect=%s retry_in=%ds",
                            *item,
                            type(error).__name__,
                            backoff[item],
                        )
                        pending_starts[item] = now + backoff[item]
                        backoff[item] = min(60, 2 * backoff[item])
                for ready, _ in selector.select(
                    timeout=min(1, config.get("flush_seconds", 30))
                ):
                    source = ready.data
                    item = (source["kind"], source["name"])
                    chunk = os.read(ready.fd, 65536)
                    if not chunk:
                        selector.unregister(ready.fileobj)
                        flush(source)
                        if source["pending"]:
                            LOG.error(
                                "source=%s incomplete native record "
                                "retained by checkpoint",
                                source["key"],
                            )
                        close_follower(source)
                        active.pop(item)
                        pending_starts[item] = time.monotonic() + backoff[item]
                        backoff[item] = min(60, 2 * backoff[item])
                        continue
                    backoff[item] = 5
                    source["pending"] += chunk
                    while b"\n" in source["pending"]:
                        line, source["pending"] = source["pending"].split(b"\n", 1)
                        if not line:
                            continue
                        encoded = follow_record(
                            source["kind"],
                            source["name"],
                            line + b"\n",
                            source["position"],
                            source["replay"],
                        )
                        if encoded is not None:
                            source["batch"].extend(encoded)
                            source["records"] += 1
                        if len(source["batch"]) >= 1024 * 1024:
                            flush(source)
                    if len(source["pending"]) > 16 * 1024 * 1024:
                        msg = "native record exceeds 16 MiB"
                        raise RuntimeError(msg)
                for source in active.values():
                    if source["batch"] and time.monotonic() >= source["flush_at"]:
                        flush(source)
        finally:
            flush_error = None
            for source in active.values():
                try:
                    flush(source)
                except Exception as error:  # noqa: BLE001 - close every other follower
                    flush_error = flush_error or error
                finally:
                    close_follower(source)
            if flush_error is not None:
                raise flush_error


def execute(config: dict) -> dict:
    """Rotate active files and run one serialized archive maintenance pass."""
    rotation_error = None
    if config.get("logrotate_config"):
        rotated = subprocess.run(
            [
                "/usr/sbin/logrotate",
                "--state",
                str(Path(config["state_dir"]) / "logrotate.state"),
                config["logrotate_config"],
            ],
            capture_output=True,
            timeout=60,
            check=False,
        )
        if rotated.returncode:
            rotation_error = f"logrotate exited {rotated.returncode}"
    result = run_policy(config, apply=True)
    if rotation_error:
        result["errors"].append(rotation_error)
    return result


def begin_logging(name: str) -> Path:
    """Initialize private automatic diagnostics and terminal progress."""
    folder = Path(tempfile.mkdtemp(prefix=name + "-", dir="/tmp"))
    folder.chmod(0o700)
    path = folder / (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + ".log")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    handler = logging.StreamHandler(os.fdopen(fd, "w"))
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    handler.setFormatter(formatter)
    terminal = logging.StreamHandler()
    terminal.setFormatter(formatter)
    LOG.setLevel(logging.INFO)
    LOG.addHandler(handler)
    LOG.addHandler(terminal)
    LOG.info("execution log: %s", path)
    return path


def main() -> int:
    """Run the command and report its real exit status with diagnostics."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="/etc/bot-log-retention.json")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="perform changes; default is a read-only dry run",
    )
    parser.add_argument(
        "--follow", action="store_true", help="continuously follow native event streams"
    )
    parser.add_argument(
        "--validate", action="store_true", help="validate configuration only"
    )
    args = parser.parse_args()
    log_path = begin_logging("bot-log-retention")
    started, code = time.monotonic(), 1
    try:
        with Path(args.config).open() as source:
            config = json.load(source)
        validate_config(config)
        if config.get("hostname") and socket.gethostname() != config["hostname"]:
            msg = "configuration hostname does not match this machine"
            raise ValueError(msg)  # noqa: TRY301 - report a sanitized CLI failure
        if args.validate:
            print(json.dumps({"valid": True, "hostname": socket.gethostname()}))
            code = 0
            return code
        if args.apply and args.follow:
            msg = "choose --apply or --follow"
            raise ValueError(msg)  # noqa: TRY301 - report a sanitized CLI failure
        if args.apply or args.follow:
            private_directory(config["state_dir"])
            with directory(config["state_dir"]) as parent:
                fd = os.open(
                    "follow.lock" if args.follow else "run.lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent,
                )
            with os.fdopen(fd, "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if args.follow:
                    follow_streams(config)
                    code = 0
                    return code
                result = execute(config)
        else:
            result = run_policy(config, apply=False)
        print(json.dumps(result, sort_keys=True))
        LOG.info(
            "archives=%s; compressed=%d (%s -> %s); "
            "deleted=%d (%s logical archive bytes)",
            human_bytes(result["archive_bytes_after"]),
            result["compressed_files"],
            human_bytes(result["compression_input_bytes"]),
            human_bytes(result["compression_output_bytes"]),
            result["deleted_files"],
            human_bytes(result["deleted_archive_bytes"]),
        )
        if result["retention_status"].startswith("blocked"):
            LOG.warning(
                "archive pressure: %s; protected=%s eligible=%s; "
                "no age safeguard relaxed",
                result["retention_status"],
                human_bytes(result["protected_archive_bytes"]),
                human_bytes(result["eligible_archive_bytes"]),
            )
        code = 1 if result["errors"] else 0
    except BlockingIOError:
        LOG.info("another shared retention run holds the lock; no changes")
        code = 0
        return code
    except Exception as error:  # noqa: BLE001 - command boundary reports all failures
        LOG.error("%s: %s", type(error).__name__, str(error))  # noqa: TRY400 - sanitized
    finally:
        LOG.info(
            "finished rc=%d elapsed=%.3fs; execution log: %s",
            code,
            time.monotonic() - started,
            log_path,
        )
    return code


if __name__ == "__main__":
    sys.exit(main())
