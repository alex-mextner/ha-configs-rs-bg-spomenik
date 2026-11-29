#!/usr/bin/env python3
"""Publish one complete, checksummed native delivery directory from container CI."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

REQUIRED = (
    "uxplay",
    "build/uxplay-kodi-fixture",
    "build/uxplay-eld-fixture",
    "runtime-closure.json",
    "uxplay-source.tar.gz",
    "fdk-aac-fixture-source.tar.gz",
    "source-manifest.json",
    "kodi_renderer.cpp",
    "kodi_renderer.h",
    "uxplay-kodi.patch",
    "receipt.json",
    "native-tests.log",
)


def package() -> None:
    """Fail a successful build if any reviewed source or proof is missing."""
    output = Path(os.environ["UXPLAY_OUTPUT"])
    bundle = output / "artifact"
    bundle.mkdir(mode=0o700, exist_ok=True)
    receipt_path = output / "receipt.json"
    receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
    verified = receipt.get("status") == "native-callback-contract-verified"
    missing = []
    for relative in REQUIRED:
        source = output / relative
        if not source.is_file():
            missing.append(relative)
            continue
        target = bundle / relative
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(source, target)
    run_id, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    log = Path(tempfile.gettempdir()) / f"uxplay-native-{run_id}-{attempt}.log"
    if log.is_file():
        shutil.copy2(log, bundle / "build.log")
    files = {
        str(path.relative_to(bundle)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(bundle.rglob("*"))
        if path.is_file() and path.name != "artifact-manifest.json"
    }
    manifest = {
        "schema_version": 1,
        "repository_commit": os.environ["GITHUB_SHA"],
        "native_tests_passed": verified,
        "complete": not missing,
        "missing": missing,
        "files": files,
    }
    (bundle / "artifact-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n"
    )
    if verified and missing:
        message = "Verified native artifact is incomplete: " + ", ".join(missing)
        raise RuntimeError(message)


if __name__ == "__main__":
    package()
