# Copyright (C) 2026 alex-mextner
"""Read-only verification of the exact installed phone playback dependencies."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

MAX_BYTES = 256 * 1024
ADAPTER_FILES = (
    "addon.xml",
    "default.py",
    "cast_events.py",
    "service.py",
    "phone_pairing.py",
)
PROVIDER_FILES = ("innertube.py", "dash.py")
EXPECTED_PATHS = {
    *(".kodi/addons/plugin.video.hayoutube/" + name for name in ADAPTER_FILES),
    *(
        ".kodi/addons/plugin.video.smarttube/resources/lib/" + name
        for name in PROVIDER_FILES
    ),
}
MANIFEST = Path(__file__).with_suffix(".json")


def _bytes(path: Path) -> bytes:
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid not in {0, os.getuid()}
        or metadata.st_size > MAX_BYTES
    ):
        message = "dependency_invalid"
        raise ValueError(message)
    with path.open("rb") as stream:
        value = stream.read(MAX_BYTES + 1)
    if len(value) > MAX_BYTES:
        message = "dependency_oversize"
        raise ValueError(message)
    return value


def installed_dependencies_ready(home: Path, manifest: Path = MANIFEST) -> bool:
    """Verify packaged adapter/provider bytes without imports, RPC or extraction."""
    try:
        receipt = json.loads(_bytes(manifest))
        if set(receipt) != {"version", "files"} or receipt["version"] != 1:
            return False
        files = receipt["files"]
        if not isinstance(files, dict) or set(files) != EXPECTED_PATHS:
            return False
        for relative, expected in files.items():
            path = home / relative
            if any(
                parent.is_symlink() for parent in path.parents if parent != home.parent
            ):
                return False
            if hashlib.sha256(_bytes(path)).hexdigest() != expected:
                return False
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return True
