#!/usr/bin/env python3
# Copyright (c) 2026
# ruff: noqa: T201, S603
# Structured CLI output; fixed native command arrays never use a shell.
"""Bound verified SRB Docker transports without recreating containers."""

from __future__ import annotations

import argparse
import copy
import hashlib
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
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode

if TYPE_CHECKING:
    from collections.abc import Callable

TARGETS = {
    "bot": "super-report-bot",
    "bot-main": "super-report-bot-main",
    "bge-server": "bge-server",
}
OPTIONS = {"max-size": "50m", "max-file": "5"}
PRIVATE_FILE = 0o600
PRIVATE_DIR = 0o700
MAX_SOURCE_BYTES = 2 * 1024 * 1024
LOG = logging.getLogger("bot-docker-logging")


class ConfigurationError(ValueError):
    """A fixed diagnostic code whose text never contains source data."""


def digest(content: bytes) -> str:
    """Identify exact source bytes without exposing their contents."""
    return hashlib.sha256(content).hexdigest()


def mapping(node: Node) -> dict[str, tuple[ScalarNode, Node]]:
    """Read unique scalar mapping keys while retaining source positions."""
    if not isinstance(node, MappingNode):
        reason = "unsupported_mapping"
        raise ConfigurationError(reason)
    result = {}
    for key, value in node.value:
        if not isinstance(key, ScalarNode) or key.value in result:
            reason = "duplicate_or_complex_key"
            raise ConfigurationError(reason)
        result[key.value] = (key, value)
    return result


def desired_logging(current: Any) -> dict[str, Any]:
    """Preserve every other logging option while setting the two native bounds."""
    if not isinstance(current, dict):
        reason = "unsupported_logging_mapping"
        raise ConfigurationError(reason)
    desired = copy.deepcopy(current)
    if desired.get("driver", "json-file") != "json-file":
        reason = "unexpected_logging_driver"
        raise ConfigurationError(reason)
    options = desired.get("options", {})
    if not isinstance(options, dict):
        reason = "unsupported_logging_options"
        raise ConfigurationError(reason)
    desired["driver"] = "json-file"
    desired["options"] = {**options, **OPTIONS}
    return desired


def render(source: str, services: tuple[str, ...]) -> str:
    """Edit only selected logging properties and prove all other YAML data unchanged."""
    if (
        not services
        or len(set(services)) != len(services)
        or set(services) - TARGETS.keys()
    ):
        reason = "unapproved_service_selection"
        raise ConfigurationError(reason)
    root = mapping(yaml.compose(source, Loader=yaml.SafeLoader))
    if "services" not in root:
        reason = "missing_services"
        raise ConfigurationError(reason)
    service_nodes = mapping(root["services"][1])
    before = yaml.safe_load(source)
    expected = copy.deepcopy(before)
    lines = source.splitlines(keepends=True)
    edits = []
    newline = "\r\n" if "\r\n" in source else "\n"
    for name in services:
        if name not in service_nodes:
            reason = "missing_selected_service"
            raise ConfigurationError(reason)
        service_key, service_node = service_nodes[name]
        properties = mapping(service_node)
        if not properties or service_node.start_mark.index < service_key.end_mark.index:
            reason = "unsupported_service_alias_or_empty_mapping"
            raise ConfigurationError(reason)
        current = before["services"][name].get("logging", {})
        desired = desired_logging(current)
        expected["services"][name]["logging"] = desired
        if current == desired:
            continue
        first_key = next(iter(properties.values()))[0]
        indent = first_key.start_mark.column
        if "logging" in properties:
            key, value = properties["logging"]
            if value.start_mark.index < key.end_mark.index:
                reason = "shared_logging_alias"
                raise ConfigurationError(reason)
            header = lines[key.start_mark.line]
            if re.search(r"[&*][A-Za-z0-9_-]+", header):
                reason = "shared_logging_anchor"
                raise ConfigurationError(reason)
            start = key.start_mark.line
            end = value.end_mark.line + int(value.end_mark.column > indent)
        else:
            start = end = first_key.start_mark.line
        block = yaml.safe_dump({"logging": desired}, sort_keys=False)
        replacement = "".join(
            " " * indent + line + newline for line in block.splitlines()
        )
        edits.append((start, end, replacement))
    for start, end, replacement in sorted(edits, reverse=True):
        lines[start:end] = [replacement]
    result = "".join(lines)
    if yaml.safe_load(result) != expected:
        reason = "unexpected_configuration_change"
        raise ConfigurationError(reason)
    return result


def read_regular(path: Path) -> tuple[bytes, os.stat_result]:
    """Read a bounded regular file without following a final symlink."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SOURCE_BYTES:
            reason = "unsupported_source_file"
            raise ConfigurationError(reason)
        with os.fdopen(os.dup(fd), "rb") as stream:
            return stream.read(MAX_SOURCE_BYTES + 1), info
    finally:
        os.close(fd)


def sync_directory(directory: Path) -> None:
    """Make directory entries durable before the original is replaced."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def private_backup(directory: Path, content: bytes) -> Path:
    """Keep a durable private original outside the application's Git checkout."""
    missing = []
    parent = directory
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for part in [directory, *directory.parents]:
        if part.is_symlink():
            reason = "backup_directory_symlink"
            raise ConfigurationError(reason)
    for part in reversed(missing):
        part.mkdir(mode=PRIVATE_DIR)
    directory.chmod(PRIVATE_DIR)
    run = directory / uuid.uuid4().hex
    run.mkdir(mode=PRIVATE_DIR)
    backup = run / "docker-compose.yml"
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    for part in dict.fromkeys([run, directory, *missing, parent]):
        sync_directory(part)
    return backup


def apply(
    path: Path,
    services: tuple[str, ...],
    expected_sha256: str,
    backup_dir: Path,
    *,
    validator: Callable[[str], None],
) -> dict[str, Any]:
    """Validate, back up and atomically install only a reviewed unchanged source."""
    original, info = read_regular(path)
    if digest(original) != expected_sha256:
        reason = "source_hash_changed"
        raise ConfigurationError(reason)
    rendered = render(original.decode(), services)
    validator(rendered)
    current, current_info = read_regular(path)
    if current != original or (current_info.st_dev, current_info.st_ino) != (
        info.st_dev,
        info.st_ino,
    ):
        reason = "source_changed_during_validation"
        raise ConfigurationError(reason)
    if rendered.encode() == original:
        return {"changed": False, "sha256": expected_sha256, "backup": None}
    backup = private_backup(backup_dir, original)
    fd, temporary = tempfile.mkstemp(
        prefix=".bot-logging-", suffix=".yml", dir=path.parent
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchown(stream.fileno(), info.st_uid, info.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
            stream.write(rendered.encode())
            stream.flush()
            os.fsync(stream.fileno())
        current, current_info = read_regular(path)
        if current != original or (current_info.st_dev, current_info.st_ino) != (
            info.st_dev,
            info.st_ino,
        ):
            reason = "source_changed_before_replace"
            raise ConfigurationError(reason)
        Path(temporary).replace(path)
        sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return {"changed": True, "sha256": digest(rendered.encode()), "backup": str(backup)}


def docker_command() -> str:
    """Resolve the installed Docker executable before using fixed arguments."""
    executable = shutil.which("docker")
    if executable is None:
        reason = "docker_unavailable"
        raise ConfigurationError(reason)
    return executable


def validate_compose(source: str, directory: Path) -> None:
    """Ask Compose to validate stdin without printing interpolated secrets."""
    result = subprocess.run(
        [
            docker_command(),
            "compose",
            "--project-directory",
            str(directory),
            "-f",
            "-",
            "config",
            "--quiet",
        ],
        input=source,
        text=True,
        capture_output=True,
        cwd=directory,
        timeout=60,
        check=False,
    )
    if result.returncode:
        reason = "compose_validation_failed"
        raise ConfigurationError(reason)


def inventory(path: Path, services: tuple[str, ...]) -> list[dict[str, Any]]:
    """Return only approved container identities and mount fingerprints."""
    names = [TARGETS[name] for name in services]
    result = subprocess.run(
        [docker_command(), "inspect", *names],
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        reason = "container_inspection_failed"
        raise ConfigurationError(reason)
    output = []
    for container in json.loads(result.stdout):
        labels = container["Config"].get("Labels") or {}
        service = labels.get("com.docker.compose.service")
        files = labels.get("com.docker.compose.project.config_files", "").split(",")
        if (
            service not in services
            or container["Name"].lstrip("/") != TARGETS[service]
            or labels.get("com.docker.compose.project") != "super_report_bot"
            or str(path.resolve()) not in files
        ):
            reason = "container_ownership_mismatch"
            raise ConfigurationError(reason)
        if container["HostConfig"]["LogConfig"].get("Type") != "json-file":
            reason = "unexpected_native_logging_driver"
            raise ConfigurationError(reason)
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", container["Image"]):
            reason = "immutable_image_identity_missing"
            raise ConfigurationError(reason)
        output.append(
            {
                "service": service,
                "container": TARGETS[service],
                "container_id": container["Id"],
                "image_id": container["Image"],
                "mounts_sha256": digest(
                    json.dumps(container["Mounts"], sort_keys=True).encode()
                ),
                "recreation_required": any(
                    container["HostConfig"]["LogConfig"].get("Config", {}).get(key)
                    != value
                    for key, value in OPTIONS.items()
                ),
            }
        )
    if {entry["service"] for entry in output} != set(services):
        reason = "incomplete_container_inventory"
        raise ConfigurationError(reason)
    return output


def begin_logging() -> Path:
    """Automatically retain a private execution log and mirror safe progress."""
    fd, name = tempfile.mkstemp(prefix="bot-docker-logging-", suffix=".log")
    os.fchmod(fd, PRIVATE_FILE)
    stream = os.fdopen(fd, "w")
    LOG.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(message)s")
    for handler in [logging.StreamHandler(stream), logging.StreamHandler(sys.stderr)]:
        handler.setFormatter(formatter)
        LOG.addHandler(handler)
    path = Path(name)
    LOG.info("stage=start execution_log=%s", path)
    return path


def configure(args: argparse.Namespace) -> None:
    """Validate ownership and apply only an explicitly requested file edit."""
    services = tuple(args.service or TARGETS)
    source, _info = read_regular(args.compose)
    rendered = render(source.decode(), services)
    targets = inventory(args.compose, services)
    validate_compose(rendered, args.compose.parent)
    outcome = {
        "changed": rendered.encode() != source,
        "sha256": digest(source),
        "backup": None,
    }
    if args.apply:
        if not args.expected_sha256:
            reason = "expected_source_hash_required"
            raise ConfigurationError(reason)
        outcome = apply(
            args.compose,
            services,
            args.expected_sha256,
            args.backup_dir,
            validator=lambda text: validate_compose(text, args.compose.parent),
        )
        if inventory(args.compose, services) != targets:
            reason = "containers_changed_concurrently"
            raise ConfigurationError(reason)
    print(
        json.dumps(
            {
                "event": "logging.docker.configured"
                if args.apply
                else "logging.docker.plan",
                "services": services,
                "targets": targets,
                "logging": OPTIONS,
                "recreated": False,
                **outcome,
            }
        )
    )
    LOG.info(
        "stage=validated selected_services=%d changed=%s recreated=false",
        len(services),
        outcome["changed"],
    )


def main() -> int:
    """Plan or apply configuration; container recreation is a later gated step."""
    log_path = begin_logging()
    status, started = 1, time.monotonic()
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--compose", type=Path, required=True)
        parser.add_argument("--service", action="append", choices=tuple(TARGETS))
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--expected-sha256")
        parser.add_argument(
            "--backup-dir", type=Path, default=Path("/var/backups/bot-logging")
        )
        args = parser.parse_args()
        configure(args)
        status = 0
    except SystemExit as error:
        status = error.code if isinstance(error.code, int) else 1
    except Exception as error:  # noqa: BLE001 - never print parser errors containing source secrets
        code = (
            str(error)
            if isinstance(error, ConfigurationError)
            else "unexpected_failure"
        )
        LOG.error("stage=failed error_type=%s code=%s", type(error).__name__, code)  # noqa: TRY400 - no secret-bearing exception text
    finally:
        LOG.info(
            "stage=finished exit_code=%d elapsed_s=%.3f execution_log=%s",
            status,
            time.monotonic() - started,
            log_path,
        )
    return status


if __name__ == "__main__":
    sys.exit(main())
