# Copyright (C) 2026 alex-mextner
"""Load verified external MIT receiver modules without copying them into this repo."""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from ha_youtube_cast import CastRejected

PACKAGE = "_ha_youtube_cast_upstream"
MODULES = (
    "diag",
    "fileutil",
    "httpserve",
    "cast_protocol",
    "cast_lounge",
    "cast_receiver",
    "cast_discovery",
)
MAX_SOURCE_BYTES = 128 * 1024


@dataclass(frozen=True)
class Upstream:
    """Exact upstream protocol components and their diagnostic configuration."""

    protocol: ModuleType
    lounge: ModuleType
    receiver: ModuleType
    discovery: ModuleType
    diag: ModuleType
    httpserve: ModuleType


def _verified_sources(directory: Path) -> dict[str, bytes]:
    manifest_path = Path(__file__).with_suffix(".json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_names = {"LICENSE.txt"} | {
        "resources/lib/" + name + ".py" for name in MODULES
    }
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != expected_names:
        message = "upstream_manifest_invalid"
        raise CastRejected(message)
    payloads = {}
    for name, digest in files.items():
        path = directory / name
        if path.is_symlink() or not path.is_file():
            message = "upstream_source_missing"
            raise CastRejected(message)
        with path.open("rb") as stream:
            payload = stream.read(MAX_SOURCE_BYTES + 1)
        if hashlib.sha256(payload).hexdigest() != digest:
            message = "upstream_source_changed"
            raise CastRejected(message)
        payloads[name] = payload
    return payloads


def load_upstream(directory: Path) -> Upstream:
    """Verify every source/license before executing only the verified buffers."""
    payloads = _verified_sources(directory)
    package = ModuleType(PACKAGE)
    package.__path__ = []
    package.__package__ = PACKAGE
    previous = {
        name: sys.modules.get(name)
        for name in (
            PACKAGE,
            *(PACKAGE + "." + module for module in MODULES),
        )
    }
    sys.modules[PACKAGE] = package
    loaded = {}
    try:
        for name in MODULES:
            relative = "resources/lib/" + name + ".py"
            full_name = PACKAGE + "." + name
            module = ModuleType(full_name)
            module.__package__ = PACKAGE
            module.__file__ = str(directory / relative)
            sys.modules[full_name] = module
            setattr(package, name, module)
            # No reopened source or cached bytecode after digest verification.
            code = compile(
                payloads[relative], module.__file__, "exec", dont_inherit=True
            )
            exec(code, module.__dict__)  # noqa: S102 - execute exact verified upstream bytes
            loaded[name] = module
    except BaseException:
        for name, value in previous.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value
        raise
    return Upstream(
        loaded["cast_protocol"],
        loaded["cast_lounge"],
        loaded["cast_receiver"],
        loaded["cast_discovery"],
        loaded["diag"],
        loaded["httpserve"],
    )
