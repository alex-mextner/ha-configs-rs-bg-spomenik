# Copyright (c) 2026 Alex Mextner
"""Small shared primitives for local ESPHome preparation and public-file policy."""

from __future__ import annotations

import os
import re
import stat
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

    from yaml.nodes import MappingNode, Node, ScalarNode

MAX_FILE_BYTES = 1024 * 1024
MAX_CONFIG_FILES = 64
MAX_YAML_DEPTH = 64
MAX_COMPLETED_LOGS = 20
PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
INCLUDE_ITEM_DEPTH = 3
SECRET_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
BUILD_PARTS = {".esphome", ".pio", ".pioenvs", ".piolibdeps"}
SENSITIVE_KEYS = {"password", "psk", "token", "api_key", "private_key", "client_secret"}


class PolicyError(Exception):
    """Carry only deliberately sanitized diagnostics, never parser exceptions."""


@cache
def get_yaml() -> ModuleType:
    """Load YAML only when needed and give a safe dependency diagnostic."""
    try:
        return import_module("yaml")
    except ModuleNotFoundError:
        message = (
            "PyYAML is required for ESPHome YAML; use a Python with PyYAML "
            "(the Git hook accepts HA_YAML_PYTHON)"
        )
        raise PolicyError(message) from None


def completed_log(path: Path) -> tuple[float, Path] | None:
    """Recognize only this user's private, completed single-file log directory."""
    try:
        directory = path.lstat()
        if (
            not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid != os.getuid()
            or stat.S_IMODE(directory.st_mode) != PRIVATE_DIRECTORY_MODE
            or {child.name for child in path.iterdir()} != {"run.log"}
        ):
            return None
        log = path / "run.log"
        raw, metadata = read_regular(log)
        if (
            metadata.st_uid == os.getuid()
            and stat.S_IMODE(metadata.st_mode) == PRIVATE_FILE_MODE
            and b"finished rc=" in raw
            and raw.endswith(f"log={log}\n".encode())
        ):
            return metadata.st_mtime, path
    except (OSError, PolicyError):
        return None
    return None


def prune_completed_logs(directory: Path, prefix: str) -> None:
    """Keep the latest twenty completed logs; leave active or unknown files alone."""
    completed = sorted(
        (
            record
            for path in directory.glob(f"{prefix}-*")
            if (record := completed_log(path)) is not None
        ),
        reverse=True,
    )
    for _, path in completed[MAX_COMPLETED_LOGS:]:
        try:
            (path / "run.log").unlink()
            path.rmdir()
        except OSError:
            continue


class RunLog:
    """Write the same safe progress to stderr and an exclusive private /tmp log."""

    def __init__(self, prefix: str) -> None:
        """Reserve a private per-run log and report its location."""
        self.started = time.monotonic()
        directory = Path(
            tempfile.mkdtemp(
                prefix=f"{prefix}-{datetime.now(UTC):%Y%m%dT%H%M%S}-",
                dir="/tmp",
            )
        )
        prune_completed_logs(directory.parent, prefix)
        self.path = directory / "run.log"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.stream = os.fdopen(fd, "w", encoding="utf-8")
        sys.stderr.write(f"Log: {self.path}\n")
        self.event("start")

    def event(self, message: str) -> None:
        """Record only caller-supplied safe labels and metadata."""
        line = f"{datetime.now(UTC).isoformat()} {message}\n"
        self.stream.write(line)
        self.stream.flush()
        sys.stderr.write(line)
        sys.stderr.flush()

    def finish(self, code: int) -> None:
        """Record the real outcome and close the private log."""
        self.event(
            f"finished rc={code} elapsed={time.monotonic() - self.started:.3f}s "
            f"log={self.path}"
        )
        self.stream.close()


def checked_path(path: Path) -> Path:
    """Resolve a local path only after refusing every symlink component."""
    absolute = path.expanduser().absolute()
    for candidate in (absolute, *absolute.parents):
        if candidate.is_symlink():
            message = "Symlink paths are not accepted"
            raise PolicyError(message)
    return absolute.resolve()


def read_regular(path: Path) -> tuple[bytes, os.stat_result]:
    """Read a bounded regular file without following a final symlink."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            message = "Expected a regular local file"
            raise PolicyError(message)
        raw = stream.read(MAX_FILE_BYTES + 1)
        after = os.fstat(stream.fileno())
    if len(raw) > MAX_FILE_BYTES:
        message = "Input exceeds the one-megabyte file limit"
        raise PolicyError(message)
    if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
        message = "Source changed while being read; retry after the writer finishes"
        raise PolicyError(message)
    return raw, after


def document(raw: bytes) -> MappingNode:
    """Parse structure without constructing custom YAML tags or showing values."""
    yaml = get_yaml()
    try:
        node = yaml.compose(raw, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, UnicodeError, RecursionError):
        message = "Invalid YAML; source content omitted"
        raise PolicyError(message) from None
    if not isinstance(node, yaml.MappingNode):
        message = "YAML must contain one mapping"
        raise PolicyError(message)
    return node


def walk(
    node: Node, path: tuple[str, ...] = (), active: frozenset[int] = frozenset()
) -> Iterator[tuple[tuple[str, ...], Node]]:
    """Walk YAML nodes, rejecting duplicate keys and recursive aliases."""
    yaml = get_yaml()
    if id(node) in active or len(path) > MAX_YAML_DEPTH:
        message = "Cyclic or excessively nested YAML is not supported"
        raise PolicyError(message)
    yield path, node
    active = active | {id(node)}
    if isinstance(node, yaml.MappingNode):
        keys: set[str] = set()
        for key, value in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.value in keys:
                message = "YAML mapping has a duplicate or non-scalar key"
                raise PolicyError(message)
            keys.add(key.value)
            yield from walk(value, (*path, key.value), active)
    elif isinstance(node, yaml.SequenceNode):
        for index, value in enumerate(node.value):
            yield from walk(value, (*path, str(index)), active)


def inspect_yaml(raw: bytes) -> tuple[set[str], set[str], list[str], list[str]]:
    """Find private references and local dependencies; reject literal credentials."""
    yaml = get_yaml()
    refs: set[str] = set()
    api_keys: set[str] = set()
    includes: list[str] = []
    assets: list[str] = []
    for path, node in walk(document(raw)):
        if node.tag == "!secret":
            if not isinstance(node, yaml.ScalarNode) or not SECRET_NAME.fullmatch(
                node.value
            ):
                message = "A !secret reference must use a simple key name"
                raise PolicyError(message)
            refs.add(node.value)
            if path == ("api", "encryption", "key"):
                api_keys.add(node.value)
        if path:
            key = path[-1]
            sensitive = (
                key in SENSITIVE_KEYS
                or key.endswith(("_password", "_token", "_api_key"))
                or (key == "key" and "encryption" in path)
                or (key == "ssid" and path[0] == "wifi" and "ap" not in path)
            )
            if sensitive and node.tag != "!secret":
                message = (
                    f"Sensitive field at line {node.start_mark.line + 1} "
                    "must use !secret"
                )
                raise PolicyError(message)
        if node.tag.startswith("!include"):
            if node.tag != "!include" or not isinstance(node, yaml.ScalarNode):
                message = "Only explicit scalar local !include paths are supported"
                raise PolicyError(message)
            includes.append(node.value)
        if path == ("packages",) and (
            not isinstance(node, yaml.MappingNode)
            or any(value.tag != "!include" for _, value in node.value)
        ):
            message = "Private preparation requires explicit local package includes"
            raise PolicyError(message)
        if len(path) == INCLUDE_ITEM_DEPTH and path[:2] == ("esphome", "includes"):
            if not isinstance(node, yaml.ScalarNode):
                message = "C++ includes must be explicit relative files"
                raise PolicyError(message)
            assets.append(node.value)
    return refs, api_keys, includes, assets


def forbidden_artifact(name: str) -> bool:
    """Recognize private files and generated ESPHome artifacts by repository path."""
    path = Path(name)
    lower = path.name.lower()
    return (
        lower in {"secrets.yaml", "secrets.yml", ".env"}
        or (
            lower.startswith(".env.") and lower not in {".env.example", ".env.template"}
        )
        or any(part in BUILD_PARTS for part in path.parts)
        or lower.endswith((".bin", ".elf", ".map", ".esphomebundle.tar.gz"))
        or (
            "esphome" in path.parts
            and any(part in {"build", "dist"} for part in path.parts)
        )
    )


@dataclass
class ConfigGraph:
    """Public source bytes and required secret names for one entry point."""

    root: Path
    files: dict[Path, bytes] = field(default_factory=dict)
    references: set[str] = field(default_factory=set)
    api_keys: set[str] = field(default_factory=set)


def config_graph(entry: Path) -> ConfigGraph:
    """Follow concrete local YAML and C++ paths inside the entrypoint directory."""
    entry = checked_path(entry)
    graph = ConfigGraph(entry.parent)
    active: set[Path] = set()

    def visit(path: Path, *, parse_yaml: bool) -> None:
        path = checked_path(path)
        if not path.is_relative_to(graph.root) or forbidden_artifact(
            str(Path("esphome") / path.relative_to(graph.root))
        ):
            message = "Include escapes the config directory or names a private artifact"
            raise PolicyError(message)
        if path in active:
            message = "Cyclic local include"
            raise PolicyError(message)
        if path in graph.files:
            return
        if len(graph.files) >= MAX_CONFIG_FILES:
            message = "Too many local configuration dependencies"
            raise PolicyError(message)
        raw, _ = read_regular(path)
        graph.files[path] = raw
        if not parse_yaml:
            return
        active.add(path)
        refs, api_keys, includes, assets = inspect_yaml(raw)
        graph.references.update(refs)
        graph.api_keys.update(api_keys)
        for include, is_yaml in [(p, True) for p in includes] + [
            (p, False) for p in assets
        ]:
            relative = Path(include)
            if relative.is_absolute() or "$" in include:
                message = "Include paths must be concrete relative local files"
                raise PolicyError(message)
            parent = path.parent if is_yaml else graph.root
            visit(parent / relative, parse_yaml=is_yaml)
        active.remove(path)

    visit(entry, parse_yaml=True)
    if len(graph.api_keys) != 1:
        message = "Entry point must declare exactly one API encryption !secret"
        raise PolicyError(message)
    return graph


def source_values(raw: bytes) -> dict[str, ScalarNode]:
    """Inspect a flat private secret mapping without executing includes or tags."""
    yaml = get_yaml()
    node = document(raw)
    list(walk(node))
    values: dict[str, ScalarNode] = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode) or not isinstance(
            value, yaml.ScalarNode
        ):
            message = "Source secrets must be a flat scalar mapping"
            raise PolicyError(message)
        if key.value == "<<" or value.tag.startswith("!"):
            message = "Secret-file includes and custom tags are not supported"
            raise PolicyError(message)
        values[key.value] = value
    return values
