#!/usr/bin/env python3
# Copyright (c) 2026
# ruff: noqa: T201, S603
# CLI JSON output; fixed native commands, no shell invocation.
"""Reconcile the shared bot logging profile. Plan/check never change live policy."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import pwd
import socket
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

import bot_log_retention as retention

HERE = Path(__file__).resolve().parent
PRIVATE_MODE = 0o700
MARKER = "# Managed by debian-tweaks (bot-logging).\n"
LOG = retention.LOG


def service(config: dict, *, follow: bool = False) -> str:
    """Render a native unit with only its declared writable paths."""
    # Private mkstemp diagnostics need this path in the systemd write allowlist.
    writes = [config["archive_dir"], config["state_dir"], "/tmp"]  # noqa: S108
    if not follow:
        writes += [root["path"] for root in config["roots"]]
        if config.get("manage_pm2_logrotate"):
            writes.append("/var/www/.pm2")
    paths = " ".join("-" + path for path in sorted(set(writes)))
    text = (
        MARKER
        + "[Unit]\nDescription=Shared bot log "
        + ("capture" if follow else "retention")
        + "\n"
    )
    text += (
        "After=network.target docker.service\nStartLimitIntervalSec=0\n\n[Service]\n"
    )
    text += "Type=" + ("simple" if follow else "oneshot") + "\n"
    text += (
        "ExecStart=/usr/local/sbin/bot-log-retention "
        "--config /etc/bot-log-retention.json "
    )
    text += ("--follow" if follow else "--apply") + "\n"
    text += "Restart=always\nRestartSec=10\n" if follow else "TimeoutStartSec=5min\n"
    text += "TimeoutStopSec=30\nUMask=0077\nNice=10\nIOSchedulingClass=idle\n"
    text += "MemoryHigh=128M\nMemoryMax=256M\nNoNewPrivileges=yes\nPrivateDevices=yes\n"
    text += "ProtectSystem=strict\nProtectHome=yes\nReadWritePaths=" + paths + "\n"
    text += "RestrictAddressFamilies=AF_UNIX\n"
    if follow:
        text += "\n[Install]\nWantedBy=multi-user.target\n"
    return text


def legacy_service() -> str:
    """Render a compatibility unit that starts the common retention service."""
    return (
        MARKER + "[Unit]\nDescription=Compatibility trigger for shared bot retention\n"
        "Requires=bot-log-retention.service\nAfter=bot-log-retention.service\n\n"
        "[Service]\nType=oneshot\nExecStart=/usr/bin/true\n"
    )


def desired_files(config: dict) -> dict[str, tuple[bytes, int]]:
    """Build the complete reviewed set of managed installation files."""
    result = {
        "/usr/local/sbin/bot-log-retention": (
            (HERE / "bot_log_retention.py").read_bytes(),
            0o755,
        ),
        "/etc/systemd/system/bot-log-retention.service": (
            service(config).encode(),
            0o644,
        ),
        "/etc/systemd/system/bot-log-capture.service": (
            service(config, follow=True).encode(),
            0o644,
        ),
        "/etc/systemd/system/bot-log-retention.timer": (
            (HERE / "units/bot-log-retention.timer").read_bytes(),
            0o644,
        ),
    }
    if config.get("logrotate_config"):
        result[config["logrotate_config"]] = (
            (HERE / "bot-logrotate.conf").read_bytes(),
            0o644,
        )
    for name in config.get("legacy_services", []):
        result["/etc/systemd/system/" + name] = (legacy_service().encode(), 0o644)
    # This marker is last: app helpers yield only once the common runtime exists.
    result["/etc/bot-log-retention.json"] = (
        (json.dumps(config, indent=2) + "\n").encode(),
        0o644,
    )
    return result


def replace_file(path: Path, content: bytes, mode: int, backup_dir: Path) -> None:
    """Back up a prior regular file and atomically install its replacement."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with retention.directory(path.parent) as parent:
        try:
            original = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        except FileNotFoundError:
            original = None
        if original is not None:
            try:
                old = os.fstat(original)
                if not stat.S_ISREG(old.st_mode):
                    msg = f"refusing nonregular managed file: {path}"
                    raise ValueError(msg)
                backup_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
                target = backup_dir / (
                    str(path).strip("/").replace("/", "_") + "." + uuid.uuid4().hex
                )
                with (
                    os.fdopen(os.dup(original), "rb") as source,
                    target.open("xb") as output,
                ):
                    target.chmod(0o600)
                    while chunk := source.read(1024 * 1024):
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
            finally:
                os.close(original)
        temporary = ".bot-logging-" + uuid.uuid4().hex
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            mode,
            dir_fd=parent,
        )
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=parent)


def reconcile_files(config: dict, mode: str, root: Path = Path("/")) -> list[str]:
    """Pure filesystem stage, also exercised against a temporary installation root."""
    changes = []
    for destination, (content, permissions) in desired_files(config).items():
        path = root / destination.lstrip("/")
        try:
            info = path.lstat()
            matches = (
                stat.S_ISREG(info.st_mode)
                and path.read_bytes() == content
                and stat.S_IMODE(info.st_mode) == permissions
            )
            if root == Path("/"):
                matches = matches and info.st_uid == 0
        except FileNotFoundError:
            matches = False
        if matches:
            continue
        changes.append(destination)
        LOG.info(
            "file drift path=%s mode=%o sha256=%s",
            destination,
            permissions,
            hashlib.sha256(content).hexdigest(),
        )
        if mode == "install":
            replace_file(path, content, permissions, root / "var/backups/bot-logging")
    return changes


def command(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a fixed native command without exposing its sensitive output."""
    result = subprocess.run(
        args, capture_output=True, text=True, timeout=90, check=False
    )
    if check and result.returncode:
        # Never log PM2 environments, runtime output, or secret-bearing stderr.
        msg = f"{Path(args[0]).name} action failed (rc={result.returncode})"
        raise RuntimeError(msg)
    return result


def pm2_command(*args: str) -> list[str]:
    """Run the supported PM2 interface as the existing application user."""
    return [
        "/usr/sbin/runuser",
        "-u",
        "www-data",
        "--",
        "/usr/bin/env",
        "PM2_HOME=/var/www/.pm2",
        "PATH=/var/www/.bun/bin:/usr/bin:/bin",
        "/var/www/.bun/install/global/node_modules/pm2/bin/pm2",
        *args,
    ]


def pm2_module_present() -> bool:
    # Do not start a previously stopped PM2 daemon during a read-only check.
    """Inspect the live daemon without starting a missing daemon."""
    if not Path("/var/www/.pm2/pm2.pid").is_file():
        return False
    data = json.loads(command(pm2_command("jlist")).stdout)
    return any(item.get("name") == "pm2-logrotate" for item in data)


def converge(config: dict, mode: str) -> list[str]:  # noqa: PLR0912, PLR0915
    # Keep reconciliation order explicit: new policy before retiring old owners.
    """Reconcile files and units before retiring obsolete retention owners."""
    retention.validate_config(config)
    if socket.gethostname() != config["hostname"]:
        msg = "profile hostname does not match this machine"
        raise ValueError(msg)
    if os.geteuid() != 0:
        msg = "root is required to inspect and reconcile system policy"
        raise PermissionError(msg)
    changes = reconcile_files(config, mode)
    for path in (config["archive_dir"], config["state_dir"]):
        target = Path(path)
        try:
            with retention.directory(target) as fd:
                info = os.fstat(fd)
                good = info.st_uid == 0 and stat.S_IMODE(info.st_mode) == PRIVATE_MODE
        except FileNotFoundError:
            good = False
        if not good:
            changes.append(path)
            LOG.info("private directory drift: %s", path)
            if mode == "install":
                retention.private_directory(path)
    for root in config["roots"]:
        try:
            with retention.directory(root["path"]) as fd:
                info = os.fstat(fd)
                if info.st_uid != pwd.getpwnam(root["owner"]).pw_uid:
                    raise ValueError("unexpected log directory owner: " + root["path"])
                if stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
                    changes.append(root["path"])
                    LOG.info("log directory mode -> 0700: %s", root["path"])
                    if mode == "install":
                        os.fchmod(fd, 0o700)
        except FileNotFoundError:
            pass  # a fresh machine may not have application state yet
    units = ["bot-log-capture.service", "bot-log-retention.timer"]
    for unit in units:
        enabled = (
            command(
                ["systemctl", "is-enabled", "--quiet", unit], check=False
            ).returncode
            == 0
        )
        active = (
            command(["systemctl", "is-active", "--quiet", unit], check=False).returncode
            == 0
        )
        if not (enabled and active):
            changes.append(unit)
            LOG.info("unit drift: enable and start %s", unit)
    old_timers = []
    for timer in config.get("legacy_timers", []):
        enabled = (
            command(
                ["systemctl", "is-enabled", "--quiet", timer], check=False
            ).returncode
            == 0
        )
        active = (
            command(
                ["systemctl", "is-active", "--quiet", timer], check=False
            ).returncode
            == 0
        )
        if enabled or active:
            old_timers.append(timer)
            changes.append(timer)
            LOG.info(
                "legacy timer drift: disable %s after shared policy validates", timer
            )
    pm2_present = config.get("manage_pm2_logrotate") and pm2_module_present()
    if pm2_present:
        changes.append("pm2-logrotate")
        LOG.info(
            "PM2 module drift: replace pm2-logrotate with native logrotate + reloadLogs"
        )
    if mode == "install":
        command(["/usr/local/sbin/bot-log-retention", "--validate"])
        if config.get("logrotate_config"):
            command(["/usr/sbin/logrotate", "--debug", config["logrotate_config"]])
        command(
            [
                "systemd-analyze",
                "verify",
                "/etc/systemd/system/bot-log-capture.service",
                "/etc/systemd/system/bot-log-retention.service",
                "/etc/systemd/system/bot-log-retention.timer",
            ]
        )
        command(["systemctl", "daemon-reload"])
        command(["systemctl", "enable", "--now", *units])
        if changes:
            command(["systemctl", "restart", "bot-log-capture.service"])
        for timer in old_timers:
            command(["systemctl", "disable", "--now", timer])
        if pm2_present:
            command(pm2_command("uninstall", "pm2-logrotate"))
            command(pm2_command("save"))
        LOG.info("shared policy installed; application processes were not restarted")
    return changes


def main() -> int:
    """Run the command and report its real exit status with diagnostics."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--mode", choices=("plan", "check", "install"), default="plan")
    args = parser.parse_args()
    log_path = retention.begin_logging("bot-logging-install")
    start, code = time.monotonic(), 1
    try:
        config = json.loads(Path(args.profile).read_text())
        changes = converge(config, args.mode)
        if args.mode == "install":
            remaining = converge(config, "check")
            code = 0 if not remaining else 3
            print(json.dumps({"converged": not remaining, "remaining": remaining}))
        else:
            code = 3 if changes else 0
            print(
                json.dumps(
                    {"mode": args.mode, "changes": changes, "converged": not changes}
                )
            )
    except Exception as error:  # noqa: BLE001 - command boundary reports all failures
        LOG.error("%s: %s", type(error).__name__, str(error))  # noqa: TRY400 - sanitized
    finally:
        LOG.info(
            "finished rc=%d elapsed=%.3fs; execution log: %s",
            code,
            time.monotonic() - start,
            log_path,
        )
    return code


if __name__ == "__main__":
    sys.exit(main())
