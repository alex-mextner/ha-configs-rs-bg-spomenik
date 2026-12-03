#!/usr/bin/env python3
# Copyright (c) 2026 Alex Mextner
"""Prepare a private local ESPHome build directory; default to a key-only dry run."""

from __future__ import annotations

import argparse
import base64
import binascii
import os
import secrets
import shutil
import stat
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from yaml.nodes import ScalarNode

API_KEY_BYTES = 32

if __package__:
    from .esphome_security import (
        PolicyError,
        RunLog,
        checked_path,
        config_graph,
        get_yaml,
        read_regular,
        source_values,
    )
else:
    from esphome_security import (
        PolicyError,
        RunLog,
        checked_path,
        config_graph,
        get_yaml,
        read_regular,
        source_values,
    )


def arguments() -> argparse.Namespace:
    """Accept paths and intent flags, never credential values."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--source-secrets",
        type=Path,
        required=True,
        help=(
            "Existing credentials; reuse the canonical device bundle after first setup"
        ),
    )
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument(
        "--prepare", action="store_true", help="Create a new private build directory"
    )
    parser.add_argument(
        "--harden-source",
        action="store_true",
        help="With --prepare, restrict the source file to 0600",
    )
    return parser.parse_args()


def private_write(path: Path, content: bytes) -> None:
    """Create one complete private file without following links or replacing data."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def output_path(path: Path | None) -> Path:
    """Require a fresh destination outside every Git working tree."""
    if path is None:
        message = "--prepare requires --output-dir"
        raise PolicyError(message)
    destination = checked_path(path)
    if destination.exists():
        message = "Destination exists; it will never be overwritten"
        raise PolicyError(message)
    if any(
        (parent / ".git").exists() for parent in (destination, *destination.parents)
    ):
        message = "Private output must be outside Git working trees, even ignored paths"
        raise PolicyError(message)
    return destination


def harden_source(path: Path, expected: os.stat_result) -> None:
    """Restrict only the already-scoped source inode, preserving its bytes."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        actual = os.fstat(fd)
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            message = "Source changed before permission hardening"
            raise PolicyError(message)
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def select_values(
    references: set[str], api_keys: set[str], existing: dict[str, ScalarNode]
) -> dict[str, str]:
    """Select required strings and preserve a previously provisioned device key."""
    selected: dict[str, str] = {}
    for key in sorted(references):
        if key in existing:
            value = existing[key]
            if value.tag != "tag:yaml.org,2002:str" or not value.value:
                message = "Referenced secrets must be nonempty YAML strings"
                raise PolicyError(message)
            selected[key] = value.value
        elif key in api_keys:
            selected[key] = base64.b64encode(secrets.token_bytes(API_KEY_BYTES)).decode(
                "ascii"
            )
        else:
            message = "Only a missing device API encryption key can be generated"
            raise PolicyError(message)
        if key in api_keys:
            try:
                decoded = base64.b64decode(selected[key], validate=True)
                valid_key = len(decoded) == API_KEY_BYTES and any(decoded)
            except (ValueError, binascii.Error):
                valid_key = False
            if not valid_key:
                message = "API encryption secret must be a nonzero 32-byte base64 key"
                raise PolicyError(message)

    return selected


def prepare(args: argparse.Namespace, log: RunLog) -> None:
    """Inventory public references before any explicit private preparation."""
    graph = config_graph(args.config)
    source = checked_path(args.source_secrets)
    raw, metadata = read_regular(source)
    if metadata.st_uid != os.getuid():
        message = "Source secrets must belong to the current user"
        raise PolicyError(message)
    existing = source_values(raw)
    missing: list[str] = []
    for key in sorted(graph.references):
        status = (
            "available"
            if key in existing
            else "will generate"
            if key in graph.api_keys
            else "missing"
        )
        log.event(f"{key}: {status}")
        if key not in existing and key not in graph.api_keys:
            missing.append(key)
    if missing:
        message = "Missing required secret names: " + ", ".join(missing)
        raise PolicyError(message)
    broad_permissions = bool(stat.S_IMODE(metadata.st_mode) & 0o077)
    if broad_permissions:
        log.event(
            "Source permissions are broader than 0600; "
            "explicit hardening is required for prepare"
        )
    if not args.prepare:
        log.event(
            "Dry run: no credentials copied, no key generated, "
            "no source permissions changed"
        )
        return

    destination = output_path(args.output_dir)
    if broad_permissions and not args.harden_source:
        message = "Use --harden-source with --prepare to restrict the source to 0600"
        raise PolicyError(message)
    selected = select_values(graph.references, graph.api_keys, existing)

    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Exclusive reservation: even an empty directory is refused.
    destination.mkdir(mode=0o700)
    try:
        for path, content in graph.files.items():
            private_write(destination / path.relative_to(graph.root), content)
        private_write(
            destination / "secrets.yaml",
            get_yaml()
            .safe_dump(selected, sort_keys=True, allow_unicode=True)
            .encode("utf-8"),
        )
        if args.harden_source:
            harden_source(source, metadata)
            log.event("Source permissions restricted to 0600; contents preserved")
    except BaseException:
        # This directory was created exclusively above and belongs only to this run.
        shutil.rmtree(destination)
        raise
    log.event(
        f"Prepared {len(graph.files)} public source files "
        f"and {len(selected)} private secret entries"
    )
    log.event(f"Private configuration: {destination / args.config.name}")
    log.event(
        "Keep this bundle as the canonical device key store; for future builds, "
        "use its secrets.yaml as --source-secrets to preserve API and OTA identity"
    )
    log.event("No firmware was built or uploaded")


def main() -> int:
    """Keep expected failures and all credential-bearing parser details private."""
    os.umask(0o077)
    log = RunLog("esphome-prepare")
    code = 0
    try:
        prepare(arguments(), log)
    except PolicyError as error:
        log.event(f"Refused: {error}")
        code = 2
    except OSError as error:
        log.event(f"Filesystem operation failed; errno={error.errno}; content omitted")
        code = 2
    except KeyboardInterrupt:
        log.event("Interrupted")
        code = 130
    except SystemExit as error:
        code = int(error.code or 0)
    except Exception as error:  # noqa: BLE001 - never emit a credential-bearing traceback.
        log.event(f"Unexpected {type(error).__name__}; details withheld")
        code = 2
    finally:
        log.finish(code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
