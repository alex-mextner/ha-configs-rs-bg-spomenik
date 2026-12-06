#!/usr/bin/env python3
# Copyright (c) 2026 The ha-configs-rs-bg-spomenik contributors
"""Read one known Haier LAN device; the default command never opens a socket."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import ipaddress
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "submodules/haier-local"
PIN = "1b729d2007372b07b3bc0690319d88afd99cba0a"
PROTOCOL_SHA256 = "aa9d050a6359df6299c5c48aa45ffeb3adefc93a5102c8e0d0db23ac90c66bd5"
LOG = logging.getLogger("haier_wifi_status")
MIN_TARGET_TEMP = 16
MAX_TARGET_TEMP = 30
MIN_ROOM_TEMP = 0
MAX_ROOM_TEMP = 60


class PreflightError(Exception):
    """Safe diagnostic code, containing no device or credential values."""


class SafeParser(argparse.ArgumentParser):
    """Keep invalid command-line values out of diagnostics."""

    def error(self, _message: str) -> None:
        """Return only a fixed, non-sensitive parser error."""
        message = "invalid_arguments_use_help"
        raise PreflightError(message)


def load_protocol() -> ModuleType:
    """Load only the audited protocol file, never HA's integration initializer."""
    path = SOURCE / "custom_components/haier_local/protocol.py"
    if not path.is_file():
        message = "pinned_submodule_not_initialized"
        raise PreflightError(message)
    git = shutil.which("git")
    if git is None:
        message = "git_not_available"
        raise PreflightError(message)
    try:
        head = subprocess.run(  # noqa: S603 - Fixed read-only argv, without a shell.
            [git, "-C", str(SOURCE), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as err:
        message = "source_pin_unreadable"
        raise PreflightError(message) from err
    if head != PIN or hashlib.sha256(path.read_bytes()).hexdigest() != PROTOCOL_SHA256:
        message = "source_pin_or_protocol_digest_mismatch"
        raise PreflightError(message)
    spec = importlib.util.spec_from_file_location("_haier_status_protocol", path)
    if spec is None or spec.loader is None:
        message = "protocol_import_unavailable"
        raise PreflightError(message)
    protocol = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = protocol
    spec.loader.exec_module(protocol)
    envelope = protocol._envelope  # noqa: SLF001 - Audited pinned transport seam.
    query = protocol.build_frame(0x01, b"\x4d\x01")

    def status_envelope(payload: bytes, mac: str, seq: int) -> bytes:
        if payload != query:
            message = "non_status_command_blocked"
            raise PreflightError(message)
        return envelope(payload, mac, seq)

    protocol._envelope = status_envelope  # noqa: SLF001 - Block non-query payloads.
    return protocol


def load_target(path: Path) -> dict[str, str]:
    """Accept an explicit owner-private record outside the public repository."""
    path = path.expanduser().resolve()
    if path.is_relative_to(ROOT):
        message = "target_record_must_be_outside_repository"
        raise PreflightError(message)
    try:
        info = path.stat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            message = "target_record_requires_owner_only_permissions"
            raise PreflightError(message)
        target = json.loads(path.read_text())
    except (OSError, ValueError) as err:
        message = "target_record_unreadable"
        raise PreflightError(message) from err
    if not isinstance(target, dict) or set(target) != {"host", "mac"}:
        message = "target_record_requires_only_host_and_mac"
        raise PreflightError(message)
    try:
        host = ipaddress.IPv4Address(target["host"])
    except (ValueError, TypeError) as err:
        message = "target_requires_verified_literal_lan_address"
        raise PreflightError(message) from err
    networks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if not any(host in ipaddress.IPv4Network(network) for network in networks):
        message = "target_requires_private_lan_address"
        raise PreflightError(message)
    if not isinstance(target["mac"], str):
        message = "target_requires_mac"
        raise PreflightError(message)
    mac = target["mac"].replace(":", "").replace("-", "").upper()
    if not re.fullmatch(r"[0-9A-F]{12}", mac) or mac == "000000000000":
        message = "target_requires_mac"
        raise PreflightError(message)
    return {"host": str(host), "mac": mac}


async def read_status(protocol: ModuleType, target: dict[str, str]) -> dict:
    """Exactly one bounded read_state operation. No setter is exposed."""
    client = protocol.HaierClient(target["host"], target["mac"])
    state = await asyncio.wait_for(client.read_state(), timeout=12)
    modes = {0: "auto", 1: "cool", 2: "heat", 3: "fan_only", 4: "dry"}
    fans = {0: "high", 1: "medium", 2: "low", 3: "auto"}
    if (
        state.mode not in modes
        or state.fan not in fans
        or not MIN_TARGET_TEMP <= state.target_temp <= MAX_TARGET_TEMP
        or not MIN_ROOM_TEMP <= state.current_temp <= MAX_ROOM_TEMP
    ):
        message = "unrecognized_status_layout"
        raise PreflightError(message)
    return {
        "read_only": True,
        "diagnostic_only": True,
        "verified": False,
        "power": state.power,
        "mode": modes[state.mode],
        "fan": fans[state.fan],
        "target_temperature": state.target_temp,
        "current_temperature": state.current_temp,
        "swing_vertical": state.swing_v,
        "quiet": state.quiet,
        "turbo": state.turbo,
    }


def start_log() -> tuple[Path, list[logging.Handler]]:
    """Open a unique owner-private log and mirror progress to stderr."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    fd, name = tempfile.mkstemp(
        prefix=f"haier-wifi-status-{stamp}-", suffix=".log", dir="/tmp"
    )
    os.fchmod(fd, 0o600)
    stream = os.fdopen(fd, "w")
    handlers = [logging.StreamHandler(sys.stderr), logging.StreamHandler(stream)]
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    for handler in handlers:
        handler.setFormatter(formatter)
        LOG.addHandler(handler)
    return Path(name), handlers


def main(argv: list[str] | None = None) -> int:
    """Run offline checks by default, or one explicitly requested status read."""
    log_path, handlers = start_log()
    started = time.monotonic()
    result = 1
    LOG.info("start log=%s", log_path)
    try:
        parser = SafeParser(description=__doc__)
        commands = parser.add_subparsers(dest="command")
        commands.add_parser("check", help="verify the pinned source offline (default)")
        probe = commands.add_parser(
            "probe", help="read one explicitly selected LAN device"
        )
        probe.add_argument("--target-file", type=Path, required=True)
        args = parser.parse_args(argv)
        protocol = load_protocol()
        LOG.info("pinned_source_verified commit=%s", PIN)
        if args.command != "probe":
            print(  # noqa: T201 - JSON is the CLI stdout contract.
                json.dumps(
                    {"source_pin": PIN, "network_access": False, "read_only": True}
                )
            )
        else:
            target = load_target(args.target_file)
            LOG.info("status_query_start targets=1 timeout_seconds=12")
            status = asyncio.run(read_status(protocol, target))
            print(json.dumps(status, sort_keys=True))  # noqa: T201 - CLI JSON.
            LOG.info(
                "status_query_complete result=%s", json.dumps(status, sort_keys=True)
            )
        result = 0
    except SystemExit as err:
        result = int(err.code or 0)
    except PreflightError as err:
        LOG.error("failed code=%s", err)  # noqa: TRY400 - Never log private tracebacks.
    except Exception as err:  # noqa: BLE001 - Sanitize all CLI failure diagnostics.
        # Transport exceptions may contain the private address; do not print them.
        LOG.error(  # noqa: TRY400 - The exception text may contain a private address.
            "failed code=status_read_failed exception_type=%s", type(err).__name__
        )
    finally:
        LOG.info(
            "complete exit_code=%s elapsed_seconds=%.3f log=%s",
            result,
            time.monotonic() - started,
            log_path,
        )
        for handler in handlers:
            LOG.removeHandler(handler)
            handler.flush()
        handlers[1].stream.close()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
