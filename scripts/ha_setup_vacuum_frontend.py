#!/usr/bin/env python3
# Copyright (C) 2026 alex-mextner
"""Install the audited upstream map-card release without a local frontend build."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path


class Progress:
    """Keep a private progress log and a concise stderr stream."""

    def __init__(self) -> None:
        """Open the private log before any installation work."""
        fd, name = tempfile.mkstemp(prefix="ha-vacuum-frontend-", suffix=".log")
        os.fchmod(fd, 0o600)
        self.path = Path(name)
        self.handle = os.fdopen(fd, "w", encoding="utf-8")
        self.started = time.monotonic()
        self.write(f"start log={self.path}")

    def write(self, message: str) -> None:
        """Write one timestamped message to the log and stderr."""
        line = f"{datetime.now(UTC).isoformat()} {message}"
        self.handle.write(line + "\n")
        self.handle.flush()
        sys.stderr.write(line + "\n")
        sys.stderr.flush()

    def finish(self, *, success: bool) -> None:
        """Record the outcome and elapsed time, then close the log."""
        result = "complete" if success else "failed"
        self.write(
            f"{result} elapsed_s={time.monotonic() - self.started:.1f} "
            f"log={self.path}"
        )
        self.handle.close()


def git(root: Path, *args: str) -> str:
    """Read Git metadata without changing the index."""
    executable = shutil.which("git")
    if executable is None:
        message = "Git is required to verify the recorded source pin"
        raise RuntimeError(message)
    result = subprocess.run(  # noqa: S603 - fixed Git verbs, argument list, no shell.
        [executable, "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def inside(root: Path, relative: str) -> Path:
    """Keep managed sources and artifacts within the selected checkout."""
    path = root / relative
    if not path.resolve().is_relative_to(root):
        message = "Managed path resolves outside the checkout"
        raise RuntimeError(message)
    return path


def verify_source(root: Path, spec: dict) -> Path:
    """Require both the recorded source pin and its unmodified checkout."""
    source = inside(root, spec["submodule"])
    recorded = git(root, "rev-parse", "HEAD:" + spec["submodule"])
    if recorded != spec["commit"]:
        message = "Commit the audited frontend source pin before setup"
        raise RuntimeError(message)
    if git(source, "rev-parse", "HEAD") != recorded:
        message = "Frontend checkout differs from the recorded pin"
        raise RuntimeError(message)
    if git(source, "status", "--porcelain", "--untracked-files=no"):
        message = "Frontend source contains local changes"
        raise RuntimeError(message)
    return source


def validate_existing(path: Path, expected: bytes) -> bool:
    """Never replace an unknown artifact or a symlink."""
    if path.is_symlink():
        message = f"Refusing a symlink at {path.name}"
        raise RuntimeError(message)
    if not path.exists():
        return False
    if not path.is_file() or path.read_bytes() != expected:
        message = f"{path.name} differs from the pin; preserve and reconcile it first"
        raise RuntimeError(message)
    return True


def atomic_write(path: Path, data: bytes) -> None:
    """Publish a fully verified asset, cleaning only this operation's temporary."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".vacuum-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o644)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def obtain_asset(spec: dict, destination: Path, progress: Progress) -> bytes:
    """Download at most the declared size and check the release SHA-256."""
    if destination.is_file() and not destination.is_symlink():
        payload = destination.read_bytes()
        if hashlib.sha256(payload).hexdigest() == spec["sha256"]:
            return payload
        message = "Existing map card differs from the audited release"
        raise RuntimeError(message)
    if destination.is_symlink():
        message = "Refusing a symlink for the map card"
        raise RuntimeError(message)
    prefix = (
        "https://github.com/PiotrMachowski/lovelace-xiaomi-vacuum-map-card/"
        "releases/download/"
    )
    if not spec["asset_url"].startswith(prefix):
        message = "Unexpected release host or repository"
        raise RuntimeError(message)
    progress.write(f"stage=download version={spec['version']}")
    request = urllib.request.Request(  # noqa: S310 - allowlisted HTTPS prefix.
        spec["asset_url"], headers={"User-Agent": "ha-vacuum-frontend-setup"}
    )
    with urllib.request.urlopen(  # noqa: S310 - allowlisted HTTPS prefix.
        request, timeout=45
    ) as response:
        if not response.url.startswith("https://"):
            message = "Release redirect must use HTTPS"
            raise RuntimeError(message)
        payload = response.read(spec["size"] + 1)
    if len(payload) != spec["size"]:
        message = "Release asset size differs from the audit"
        raise RuntimeError(message)
    if hashlib.sha256(payload).hexdigest() != spec["sha256"]:
        message = "Release asset checksum differs from the audit"
        raise RuntimeError(message)
    progress.write(f"stage=verified bytes={len(payload)}")
    return payload


def install(root: Path, progress: Progress) -> dict:
    """Install only the map-card asset and its retained MIT notice."""
    spec = json.loads((root / "frontend-sources.json").read_text())[
        "xiaomi-vacuum-map-card"
    ]
    progress.write("stage=verify-source")
    source = verify_source(root, spec)
    destination = inside(root, spec["destination"])
    license_path = destination.parent / "LICENSE"
    license_data = (source / "LICENSE").read_bytes()
    if b"MIT License" not in license_data:
        message = "Unexpected source license"
        raise RuntimeError(message)
    license_exists = validate_existing(license_path, license_data)
    payload = obtain_asset(spec, destination, progress)
    asset_exists = validate_existing(destination, payload)
    progress.write("stage=install")
    if not asset_exists:
        atomic_write(destination, payload)
    if not license_exists:
        atomic_write(license_path, license_data)
    return {
        "ok": True,
        "version": spec["version"],
        "sha256": spec["sha256"],
        "destination": str(destination),
        "unchanged": asset_exists and license_exists,
    }


def main() -> int:
    """Parse options and report one installation outcome with its progress log."""
    progress = Progress()
    success = False
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument(
            "--root", type=Path, default=Path(__file__).resolve().parents[1]
        )
        args = parser.parse_args()
        result = install(args.root.resolve(), progress)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        progress.write(f"error={type(error).__name__}: {error}")
        return 1
    else:
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        success = True
        return 0
    finally:
        progress.finish(success=success)


if __name__ == "__main__":
    raise SystemExit(main())
