#!/usr/bin/env python3
"""Install the audited upstream map-card release without a local frontend build."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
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
        fd, name = tempfile.mkstemp(prefix="ha-vacuum-frontend-", suffix=".log")
        os.fchmod(fd, 0o600)
        self.path = Path(name)
        self.handle = os.fdopen(fd, "w", encoding="utf-8")
        self.started = time.monotonic()
        self.write(f"start log={self.path}")

    def write(self, message: str) -> None:
        line = f"{datetime.now(UTC).isoformat()} {message}"
        self.handle.write(line + "\n")
        self.handle.flush()
        print(line, file=sys.stderr, flush=True)

    def finish(self, success: bool) -> None:
        result = "complete" if success else "failed"
        self.write(
            f"{result} elapsed_s={time.monotonic() - self.started:.1f} "
            f"log={self.path}"
        )
        self.handle.close()


def git(root: Path, *args: str) -> str:
    """Read Git metadata without changing the index."""
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def inside(root: Path, relative: str) -> Path:
    """Keep managed sources and artifacts within the selected checkout."""
    path = root / relative
    if not path.resolve().is_relative_to(root):
        raise RuntimeError("Managed path resolves outside the checkout")
    return path


def verify_source(root: Path, spec: dict) -> Path:
    """Require both the recorded source pin and its unmodified checkout."""
    source = inside(root, spec["submodule"])
    recorded = git(root, "rev-parse", "HEAD:" + spec["submodule"])
    if recorded != spec["commit"]:
        raise RuntimeError("Commit the audited frontend source pin before setup")
    if git(source, "rev-parse", "HEAD") != recorded:
        raise RuntimeError("Frontend checkout differs from the recorded pin")
    if git(source, "status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError("Frontend source contains local changes")
    return source


def validate_existing(path: Path, expected: bytes) -> bool:
    """Never replace an unknown artifact or a symlink."""
    if path.is_symlink():
        raise RuntimeError(f"Refusing a symlink at {path.name}")
    if not path.exists():
        return False
    if not path.is_file() or path.read_bytes() != expected:
        raise RuntimeError(
            f"{path.name} differs from the pin; preserve and reconcile it first"
        )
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
        raise RuntimeError("Existing map card differs from the audited release")
    if destination.is_symlink():
        raise RuntimeError("Refusing a symlink for the map card")
    prefix = (
        "https://github.com/PiotrMachowski/lovelace-xiaomi-vacuum-map-card/"
        "releases/download/"
    )
    if not spec["asset_url"].startswith(prefix):
        raise RuntimeError("Unexpected release host or repository")
    progress.write(f"stage=download version={spec['version']}")
    request = urllib.request.Request(
        spec["asset_url"], headers={"User-Agent": "ha-vacuum-frontend-setup"}
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        if not response.url.startswith("https://"):
            raise RuntimeError("Release redirect must use HTTPS")
        payload = response.read(spec["size"] + 1)
    if len(payload) != spec["size"]:
        raise RuntimeError("Release asset size differs from the audit")
    if hashlib.sha256(payload).hexdigest() != spec["sha256"]:
        raise RuntimeError("Release asset checksum differs from the audit")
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
        raise RuntimeError("Unexpected source license")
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
    progress = Progress()
    success = False
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument(
            "--root", type=Path, default=Path(__file__).resolve().parents[1]
        )
        args = parser.parse_args()
        result = install(args.root.resolve(), progress)
        print(json.dumps(result, ensure_ascii=False))
        success = True
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        progress.write(f"error={type(error).__name__}: {error}")
        return 1
    finally:
        progress.finish(success)


if __name__ == "__main__":
    raise SystemExit(main())
