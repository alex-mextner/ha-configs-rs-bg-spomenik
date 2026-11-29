# Copyright (C) 2026 alex-mextner
"""Run the reviewed phone receiver, or issue a TV code without a Kodi overlay."""

from __future__ import annotations

import argparse
import fcntl
import importlib
import ipaddress
import json
import logging
import os
import re
import runpy
import signal
import stat
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any


# Bootstrap the complete local closure before isolated imports or lazy backend use.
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
            "ha_youtube_cast_runtime",
            "ha_youtube_cast_upstream",
            "ha_youtube_cast_backend",
            "ha_youtube_cast_prepare",
        ),
    )


_bootstrap_host_modules()

from ha_youtube_cast import (  # noqa: E402 - verified isolated bundle
    CastRejected,
    reject,
)
from ha_youtube_cast_runtime import (  # noqa: E402 - verified isolated bundle
    ReceiverRuntime,
    process_start,
    write_private_json,
)
from ha_youtube_cast_upstream import (  # noqa: E402 - verified isolated bundle
    load_upstream,
)

IPV4_VERSION = 4
MIN_LAN_PREFIX = 16
CONTROL_CHAR_LIMIT = 32
PRIVATE_FILE = 0o600
PRIVATE_DIRECTORY = 0o700
MAX_CONFIG_BYTES = 16 * 1024
MAX_NAME = 80
LOG_LIMIT = 1024 * 1024
RETAIN_LOG_FILES = 40
LOG_NAME = re.compile(r"run-[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9_-]+\.log(?:\.[12])?")


def private_json(path: Path, limit: int = MAX_CONFIG_BYTES) -> dict[str, Any]:
    """Read only an owned regular private bounded configuration/state record."""
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != PRIVATE_FILE
    ):
        message = "configuration_not_private"
        raise CastRejected(message)
    with path.open("rb") as stream:
        payload = stream.read(limit + 1)
    if len(payload) > limit:
        message = "configuration_oversize"
        raise CastRejected(message)
    value = json.loads(payload)
    if not isinstance(value, dict):
        message = "configuration_invalid"
        raise CastRejected(message)
    return value


def read_config(path: Path) -> dict[str, Any]:
    """Require an explicit LAN and private state before any listener is created."""
    config = private_json(path)
    for key in ("state_directory", "upstream_directory"):
        value = Path(config[key])
        if not value.is_absolute() or value.is_symlink() or not value.is_dir():
            message = "directory_invalid"
            raise CastRejected(message)
    state = Path(config["state_directory"]).stat()
    if state.st_uid != os.getuid() or stat.S_IMODE(state.st_mode) != PRIVATE_DIRECTORY:
        message = "state_not_private"
        raise CastRejected(message)
    address = ipaddress.ip_address(config["lan_address"])
    network = ipaddress.ip_network(config["lan_cidr"])
    if (
        address.version != IPV4_VERSION
        or address not in network
        or not address.is_private
        or address.is_loopback
        or address.is_link_local
        or network.prefixlen < MIN_LAN_PREFIX
    ):
        message = "explicit_lan_required"
        raise CastRejected(message)
    name = config.get("receiver_name")
    if not isinstance(name, str) or not 0 < len(name) <= MAX_NAME:
        message = "receiver_name_invalid"
        raise CastRejected(message)
    if any(ord(char) < CONTROL_CHAR_LIMIT for char in name):
        message = "receiver_name_invalid"
        raise CastRejected(message)
    return config


class UpstreamSafeLog(logging.Handler):
    """Report upstream failures without formatting protocol/token arguments."""

    def __init__(self, target: logging.Logger) -> None:
        """Send safe area/severity metadata to the private process log."""
        super().__init__(level=logging.WARNING)
        self.target = target

    def emit(self, record: logging.LogRecord) -> None:
        """Exclude raw messages, pairing values and provider response bodies."""
        error_type = record.exc_info[0].__name__ if record.exc_info else "none"
        self.target.warning(
            "upstream area=%s severity=%s exception=%s",
            record.name,
            record.levelname,
            error_type,
        )


class LockedRotatingLog(RotatingFileHandler):
    """Protect a live log from another receiver or pairing process's pruning."""

    def _open(self) -> Any:
        stream = super()._open()
        os.fchmod(stream.fileno(), PRIVATE_FILE)
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return stream


def owned_log_stat(path: Path) -> os.stat_result | None:
    """Read one private log's metadata, tolerating another pruner's unlink."""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    if (
        LOG_NAME.fullmatch(path.name)
        and stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid == os.getuid()
        and stat.S_IMODE(metadata.st_mode) == PRIVATE_FILE
    ):
        return metadata
    return None


def owned_log(path: Path) -> bool:
    """Recognize only existing regular private logs in the owned directory."""
    return owned_log_stat(path) is not None


def remove_inactive_log(path: Path) -> None:
    """Leave a live process's locked log in place, including before config loads."""
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "r+") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            if (
                owned_log(path)
                and path.stat().st_ino == os.fstat(stream.fileno()).st_ino
            ):
                path.unlink()
    except (FileNotFoundError, BlockingIOError):
        pass


class RunLog:
    """Create private, bounded per-run logs automatically."""

    def __init__(self) -> None:
        """Initialize before configuration, backend or listener work."""
        directory = Path("/tmp") / ("ha-youtube-cast-" + str(os.getuid()))  # noqa: S108 - private owned automatic logs
        created = False
        try:
            directory.mkdir(mode=PRIVATE_DIRECTORY)
            created = True
        except FileExistsError:
            pass
        metadata = directory.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) != PRIVATE_DIRECTORY
        ):
            message = "log_directory_not_private"
            raise CastRejected(message)
        marker = directory / "owner.json"
        if not created and not marker.exists() and not marker.is_symlink():
            # A crash between mkdir and the marker write must remain recoverable.
            # Never claim a directory containing another program's files.
            if any(not owned_log(path) for path in directory.iterdir()):
                reject("log_directory_owner_unknown")
            created = True
        if created:
            write_private_json(marker, {"owner": "ha-youtube-cast", "version": 1})
        elif private_json(marker) != {"owner": "ha-youtube-cast", "version": 1}:
            message = "log_directory_owner_unknown"
            raise CastRejected(message)
        self.directory = directory
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        fd, path = tempfile.mkstemp(
            prefix="run-" + stamp + "-", suffix=".log", dir=directory
        )
        os.close(fd)
        self.path = Path(path)
        self.logger = logging.getLogger("ha_youtube_cast")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.logger.handlers.clear()
        formatter = logging.Formatter("%(asctime)sZ %(levelname)s %(message)s")
        formatter.converter = time.gmtime
        self.file = LockedRotatingLog(
            self.path,
            maxBytes=LOG_LIMIT,
            backupCount=2,
            encoding="utf-8",
        )
        self.console = logging.StreamHandler(sys.stderr)
        for handler in (self.file, self.console):
            handler.setFormatter(formatter)
            self.logger.addHandler(handler)
        self.logger.info("starting log=%s", self.path)
        self.prune(None)

    def prune(self, active: str | None) -> None:
        """Bound own named logs while retaining the running daemon and this run."""
        candidates = []
        for path in self.directory.iterdir():
            metadata = owned_log_stat(path)
            if metadata is not None:
                candidates.append((metadata.st_mtime, path))
        for _, path in sorted(candidates, reverse=True)[RETAIN_LOG_FILES:]:
            if path == self.path or (active and str(path).startswith(active)):
                continue
            remove_inactive_log(path)

    def close(self, code: int) -> None:
        """Record the real final status and leave the log available for inspection."""
        self.logger.info("completed rc=%s log=%s", code, self.path)
        for handler in (self.file, self.console):
            self.logger.removeHandler(handler)
            handler.close()


def pair_code(config: dict[str, Any], upstream: Any, backend: Any) -> dict[str, Any]:
    """Issue a real TV code only for a live, ready receiver; do not call Kodi."""
    state = Path(config["state_directory"])
    status = private_json(state / "status.json")
    pid = status.get("pid")
    if (
        type(pid) is not int
        or not status.get("online")
        or status.get("process_start") != process_start(pid)
        or not backend.ready()
    ):
        message = "receiver_not_ready"
        raise CastRejected(message)
    identity_path = state / "identity.json"
    private_json(identity_path)
    identity = upstream.lounge.Identity.load(str(identity_path))
    if identity.device_id != status.get("device_id") or identity.token_due():
        message = "receiver_identity_not_ready"
        raise CastRejected(message)
    transport = upstream.lounge.HttpTransport(timeout=8)
    try:
        code = upstream.lounge.get_pairing_code(
            transport,
            identity,
            config["receiver_name"],
        )
    finally:
        transport.close()
    return {
        "code": code,
        "expires_in": 300,
        "receiver_name": config["receiver_name"],
        "instruction": "YouTube → Настройки → Смотреть на телевизоре → Ввести код ТВ",  # noqa: RUF001 - Russian UI instruction
    }


def serve(config: dict[str, Any], upstream: Any, backend: Any, log: RunLog) -> None:
    """Run one receiver instance; process exit never stops active human media."""
    lock_path = Path(config["state_directory"]) / "receiver.lock"
    descriptor = os.open(
        lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, PRIVATE_FILE
    )
    with os.fdopen(descriptor, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stopping = threading.Event()

        def stop(_signal: int, _frame: Any) -> None:
            stopping.set()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        runtime = ReceiverRuntime(upstream, backend, config, log.logger)
        runtime.run(stopping)


def main() -> int:
    """Preserve JSON stdout for pairing and sanitize every operational failure."""
    os.umask(0o077)
    log = None
    code = 1
    try:
        log = RunLog()
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--config", type=Path, required=True)
        parser.add_argument("--pair-code", action="store_true")
        args = parser.parse_args()
        config = read_config(args.config)
        upstream = load_upstream(Path(config["upstream_directory"]))
        upstream.diag.configure({}, handler=UpstreamSafeLog(log.logger))
        # Installed only together with its reviewed, tested actual backend.
        module = importlib.import_module("ha_youtube_cast_backend")
        backend = module.create_backend(config)
        if not backend.ready():
            reject("backend_not_ready")
        config["_log_path"] = str(log.path)
        status_path = Path(config["state_directory"]) / "status.json"
        active_log = (
            private_json(status_path).get("log_path") if status_path.exists() else None
        )
        log.prune(active_log)
        if args.pair_code:
            result = pair_code(config, upstream, backend)
            log.logger.info("TV code issued; value excluded from logs")
            print(json.dumps(result, ensure_ascii=False), flush=True)  # noqa: T201 - machine-readable pairing result
        else:
            serve(config, upstream, backend, log)
        code = 0
    except Exception as error:  # noqa: BLE001 - sanitized lifecycle boundary
        reason = str(error) if isinstance(error, CastRejected) else "operational_error"
        if not re.fullmatch(r"[a-z_]{1,80}", reason):
            reason = "operational_error"
        if log is None:
            print(  # noqa: T201 - private log initialization failed; sanitize stderr
                "receiver startup failed code="
                + reason
                + " exception="
                + type(error).__name__,
                file=sys.stderr,
            )
        else:
            log.logger.error(  # noqa: TRY400 - never expose provider exception text
                "failed code=%s exception=%s", reason, type(error).__name__
            )
    finally:
        if log is not None:
            log.close(code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
