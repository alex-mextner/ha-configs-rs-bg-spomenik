# Copyright (C) 2026 alex-mextner
"""Load the pinned WebSocket transport from the adjacent deployment wheel."""

from __future__ import annotations

import hashlib
import importlib
import importlib.machinery
import importlib.metadata
import importlib.util
import os
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

VERSION = "1.8.0"
WHEEL_NAME = "websocket_client-1.8.0-py3-none-any.whl"
WHEEL_SHA256 = "17b44cc997f5c498e809b22cdf2d9c7a9e71c02c8cc2b6c56e7c2d1239bfa526"
MAX_WHEEL_BYTES = 1024 * 1024
WRITABLE_BY_OTHERS = 0o022


def _verified_wheel(path: Path) -> None:
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid not in {0, os.getuid()}
        or metadata.st_mode & WRITABLE_BY_OTHERS
        or metadata.st_size > MAX_WHEEL_BYTES
    ):
        message = "websocket_wheel_invalid"
        raise ImportError(message)
    with path.open("rb") as stream:
        payload = stream.read(MAX_WHEEL_BYTES + 1)
    if hashlib.sha256(payload).hexdigest() != WHEEL_SHA256:
        message = "websocket_wheel_mismatch"
        raise ImportError(message)


def _module_from_wheel(wheel: Path) -> ModuleType:
    _verified_wheel(wheel)
    origin = str(wheel / "websocket" / "__init__.py")
    module = sys.modules.get("websocket")
    if module is not None:
        if getattr(module, "__file__", None) != origin:
            message = "websocket_module_conflict"
            raise ImportError(message)
        return module
    spec = importlib.machinery.PathFinder.find_spec("websocket", [str(wheel)])
    if spec is None or spec.loader is None or spec.origin != origin:
        message = "websocket_wheel_unloadable"
        raise ImportError(message)
    module = importlib.util.module_from_spec(spec)
    existing = set(sys.modules)
    sys.modules["websocket"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        for name in set(sys.modules) - existing:
            if name == "websocket" or name.startswith("websocket."):
                sys.modules.pop(name, None)
        raise
    return module


def _installed_module() -> ModuleType:
    """Permit an exact managed environment when no adjacent wheel is present."""
    distribution = importlib.metadata.distribution("websocket-client")
    if distribution.version != VERSION:
        message = "websocket_version_mismatch"
        raise ImportError(message)
    module = importlib.import_module("websocket")
    expected = Path(distribution.locate_file("websocket/__init__.py")).resolve()
    if Path(module.__file__).resolve() != expected:
        message = "websocket_module_conflict"
        raise ImportError(message)
    return module


def load() -> ModuleType:
    """Use the same verified loader for readiness and connection creation."""
    wheel = Path(__file__).resolve().with_name(WHEEL_NAME)
    # lexists includes broken symlinks: a present invalid wheel must fail closed.
    module = (
        _module_from_wheel(wheel) if os.path.lexists(wheel) else _installed_module()
    )
    if getattr(module, "__version__", None) != VERSION:
        message = "websocket_version_mismatch"
        raise ImportError(message)
    return module


def available() -> bool:
    """Inspect local capability only; never connect, install, or fetch anything."""
    try:
        load()
    except (ImportError, OSError, ValueError, TypeError):
        return False
    return True
