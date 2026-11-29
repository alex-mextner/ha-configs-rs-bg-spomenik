# Copyright (C) 2026 alex-mextner
"""Concrete installed-file fixture; the resolver itself is replaced by tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

HOST = Path(__file__).resolve().parents[2] / "scripts/host"


def install_dependencies(home: Path) -> Path:
    """Copy the actual adapter and represent the separately tested provider boundary."""
    receipt = json.loads((HOST / "ha_youtube_cast_installation.json").read_text())
    for relative in receipt["files"]:
        target = home / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if "plugin.video.hayoutube/" in relative:
            payload = (HOST / "kodi/plugin.video.hayoutube" / target.name).read_bytes()
        else:
            payload = b"# Synthetic resolver boundary; never imported.\n"
        target.write_bytes(payload)
        receipt["files"][relative] = hashlib.sha256(payload).hexdigest()
    manifest = home / "fixture-installation.json"
    manifest.write_text(json.dumps(receipt))
    return manifest
