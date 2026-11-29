#!/usr/bin/env python3
# Copyright (c) 2026 Alex Ultra
"""Verify the exact PETKIT 1.12.0 source, successful main CI and HACS package."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

_LOGGER = logging.getLogger(__name__)

REPOSITORY = "alex-mextner/ha-petkit"
VERSION = "1.12.0"
PREFIX = "custom_components/petkit_ble/"
BUNDLE = "www/petkit-ble-card.js"
WORKFLOW = ".github/workflows/card.yml"
JOBS = {
    "Card build and browser interactions",
    "Packaged integration on HA 2026.9.3",
    "Publish tested HACS package",
    "Card and editor in native Home Assistant frontend",
}
FIELDS = {
    "schema",
    "source_commit",
    "version",
    "bundle_sha256",
    "package_sha256",
    "run_id",
}
MAX_PACKAGE = 4 * 1024 * 1024
MAX_MEMBER = 2 * 1024 * 1024
MAX_TOTAL = 16 * 1024 * 1024


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        require(key not in result, "Duplicate JSON key")
        result[key] = value
    return result


def read_lock(data: bytes) -> dict:
    require(len(data) <= 16384, "Oversize build manifest")
    value = json.loads(data, object_pairs_hook=unique_object)
    require(
        isinstance(value, dict) and set(value) == FIELDS,
        "Unexpected build manifest fields",
    )
    require(
        value["schema"] == "petkit-ble-build/v1" and value["version"] == VERSION,
        "Unexpected package schema/version",
    )
    for name, length in (
        ("source_commit", 40),
        ("bundle_sha256", 64),
        ("package_sha256", 64),
    ):
        require(
            isinstance(value[name], str)
            and re.fullmatch(rf"[0-9a-f]{{{length}}}", value[name]) is not None,
            "Invalid " + name,
        )
    require(
        type(value["run_id"]) is int and value["run_id"] > 0, "Invalid actual CI run id"
    )
    return value


def release_urls(lock: dict) -> dict[str, str]:
    base = f"https://github.com/{REPOSITORY}/releases/download/v{lock['version']}/"
    return {"package": base + "petkit_ble.zip", "manifest": base + "petkit-build.json"}


def fetch(url: str, limit: int) -> bytes:
    # Callers derive every URL from the fixed GitHub repository and validated lock.
    request = urllib.request.Request(  # noqa: S310 - fixed HTTPS GitHub URLs
        url,
        headers={
            "User-Agent": "PETKIT-package-verifier/1",
            "Accept": "application/vnd.github+json"
            if "api.github.com/" in url
            else "application/octet-stream",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - audited HTTPS request
        data = response.read(limit + 1)
    require(len(data) <= limit, "Download exceeds bounded size")
    return data


def verify_ci(lock: dict) -> dict:
    """Read real GitHub state after publishing; no local CI equivalent exists."""
    base = f"https://api.github.com/repos/{REPOSITORY}/actions/runs/{lock['run_id']}"
    run = json.loads(fetch(base, 2 * 1024 * 1024))
    for key, expected in {
        "id": lock["run_id"],
        "head_sha": lock["source_commit"],
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "path": WORKFLOW,
    }.items():
        require(run.get(key) == expected, "Actual source CI mismatch: " + key)
    require(
        run.get("repository", {}).get("full_name") == REPOSITORY, "Wrong CI repository"
    )
    require(
        run.get("head_repository", {}).get("full_name") == REPOSITORY,
        "Wrong CI head repository",
    )
    attempt = run.get("run_attempt")
    require(type(attempt) is int and attempt > 0, "Missing actual CI attempt")
    result = json.loads(
        fetch(base + f"/attempts/{attempt}/jobs?per_page=100", 2 * 1024 * 1024)
    )
    jobs = result.get("jobs", [])
    require(
        result.get("total_count") == len(jobs) and len(jobs) <= 100,
        "Incomplete CI jobs response",
    )
    selected = []
    for name in sorted(JOBS):
        matches = [job for job in jobs if job.get("name") == name]
        require(
            len(matches) == 1
            and matches[0].get("status") == "completed"
            and matches[0].get("conclusion") == "success",
            "Required real CI job did not succeed: " + name,
        )
        selected.append(
            {
                key: matches[0].get(key)
                for key in ("id", "name", "status", "conclusion", "completed_at")
            }
        )
    final = json.loads(fetch(base, 2 * 1024 * 1024))
    require(
        all(
            final.get(key) == run.get(key)
            for key in (
                "id",
                "head_sha",
                "status",
                "conclusion",
                "run_attempt",
                "updated_at",
            )
        ),
        "CI changed during verification",
    )
    return {
        "url": f"https://github.com/{REPOSITORY}/actions/runs/{lock['run_id']}",
        **{
            key: run[key]
            for key in (
                "id",
                "head_sha",
                "head_branch",
                "event",
                "status",
                "conclusion",
                "path",
                "run_attempt",
                "updated_at",
            )
        },
        "required_jobs": selected,
        "verified_at": dt.datetime.now(dt.UTC).isoformat(),
    }


def git(source: Path, *args: str) -> bytes:
    executable = shutil.which("git")
    require(executable is not None, "Git executable is unavailable")
    # Internal callers supply read-only subcommands and validated Git identifiers.
    return subprocess.check_output(  # noqa: S603 - argument vector only; no shell
        [executable, "-C", str(source), *args], stderr=subprocess.PIPE, timeout=60
    )


def integration_files(source: Path, source_commit: str) -> dict[str, bytes]:
    rows = git(source, "ls-tree", "-r", "-z", source_commit, "--", PREFIX).split(b"\0")
    tracked = {}
    for row in rows:
        if not row:
            continue
        info, raw_path = row.split(b"\t", 1)
        mode, kind, blob = info.decode().split()
        name = raw_path.decode()
        require(
            mode == "100644" and kind == "blob" and name.startswith(PREFIX),
            "Unsupported tracked integration entry",
        )
        tracked[name[len(PREFIX) :]] = git(source, "cat-file", "blob", blob)
    require(
        {"manifest.json", "__init__.py", "frontend.py", "LICENSE"} <= tracked.keys(),
        "Incomplete tracked integration source",
    )
    require(BUNDLE not in tracked, "This release contract requires source-only Git")
    return tracked


def zip_member_name(info: zipfile.ZipInfo) -> str:
    require(
        info.orig_filename == info.filename and "\0" not in info.orig_filename,
        "Unsafe raw ZIP path",
    )
    name = info.filename.rstrip("/") if info.is_dir() else info.filename
    pure = PurePosixPath(name)
    require(
        name
        and "\\" not in name
        and "\0" not in name
        and not pure.is_absolute()
        and ".." not in pure.parts
        and name == str(pure),
        "Unsafe ZIP path",
    )
    mode = info.external_attr >> 16
    expected_type = stat.S_IFDIR if info.is_dir() else stat.S_IFREG
    require(
        stat.S_IFMT(mode) in (0, expected_type) and not info.flag_bits & 1,
        "Unsupported ZIP member type/encryption",
    )
    return name


def zip_members(package: bytes, expected: set[str]) -> dict[str, bytes]:
    allowed_dirs = {
        str(parent)
        for name in expected
        for parent in PurePosixPath(name).parents
        if str(parent) != "."
    }
    members = {}
    seen = set()
    total = 0
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        require(len(archive.infolist()) <= 200, "Too many ZIP entries")
        for info in archive.infolist():
            name = zip_member_name(info)
            require(name not in seen, "Duplicate ZIP path")
            seen.add(name)
            if info.is_dir():
                require(name in allowed_dirs, "Unexpected ZIP directory")
                require(info.file_size == 0, "Directory entry contains unexpected data")
                continue
            require(name in expected, "Unexpected ZIP member")
            require(0 <= info.file_size <= MAX_MEMBER, "Oversize ZIP member")
            total += info.file_size
            require(total <= MAX_TOTAL, "Oversize expanded package")
            members[name] = archive.read(info)
    require(
        set(members) == expected,
        "Package file set differs from exact Git source plus one generated asset",
    )
    return members


def verify_package(source: Path, lock: dict, package: bytes) -> tuple[bytes, dict]:
    """Compare ZIP bytes with fetched Git objects, without modifying the checkout."""
    require(
        len(package) <= MAX_PACKAGE and digest(package) == lock["package_sha256"],
        "Released package hash mismatch",
    )
    tracked = integration_files(source, lock["source_commit"])
    members = zip_members(package, set(tracked) | {BUNDLE})
    for name, data in tracked.items():
        require(
            members[name] == data, "Packaged source differs from pinned Git: " + name
        )
    manifest = json.loads(members["manifest.json"])
    require(
        manifest.get("domain") == "petkit_ble" and manifest.get("version") == VERSION,
        "Unexpected packaged integration manifest",
    )
    bundle = members[BUNDLE]
    require(
        1000 < len(bundle) <= MAX_MEMBER and digest(bundle) == lock["bundle_sha256"],
        "Generated card hash/size mismatch",
    )
    return bundle, {
        "source_commit": lock["source_commit"],
        "version": lock["version"],
        "package_sha256": digest(package),
        "bundle_sha256": digest(bundle),
        "bundle_member": BUNDLE,
        "tracked_integration_file_count": len(tracked),
        "all_tracked_integration_bytes_match_git": True,
        "only_generated_extra": BUNDLE,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    lock_bytes = args.lock.read_bytes()
    lock = read_lock(lock_bytes)
    require(
        git(args.source, "rev-parse", "HEAD").decode().strip() == lock["source_commit"],
        "Source checkout differs from artifact lock",
    )
    require(
        not git(
            args.source, "status", "--porcelain=v1", "--untracked-files=all"
        ).strip(),
        "Source checkout must remain clean for CI preview",
    )
    ci = verify_ci(lock)
    urls = release_urls(lock)
    companion = fetch(urls["manifest"], 16384)
    require(
        companion == lock_bytes, "Released companion differs from tracked lock bytes"
    )
    package = fetch(urls["package"], MAX_PACKAGE)
    bundle, proof = verify_package(args.source, lock, package)
    args.output.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": "petkit-package-proof/v1",
        "repository": REPOSITORY,
        "lock_sha256": digest(lock_bytes),
        "verifier_sha256": digest(Path(__file__).read_bytes()),
        "release_urls": urls,
        "source_ci": ci,
        **proof,
    }
    for name, data in {
        "petkit_ble.zip": package,
        "petkit-build.json": companion,
        "petkit-ble-card.js": bundle,
        "package-provenance.json": (json.dumps(receipt, indent=2) + "\n").encode(),
    }.items():
        with (args.output / name).open("xb") as handle:
            handle.write(data)
    require(
        not git(
            args.source, "status", "--porcelain=v1", "--untracked-files=all"
        ).strip(),
        "Source checkout changed during artifact verification",
    )
    _LOGGER.info(
        "DONE package=%s source=%s; checkout unchanged; output=%s",
        proof["package_sha256"],
        proof["source_commit"],
        args.output,
    )


def cli() -> None:
    os.umask(0o077)
    logpath = Path(tempfile.mkdtemp(prefix="petkit-package-verify-")) / "execution.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        handlers=[logging.FileHandler(logpath), logging.StreamHandler()],
    )
    _LOGGER.info("START exact released artifact verification; private log=%s", logpath)
    try:
        main()
    except Exception:
        _LOGGER.exception(
            "FAILED exact released artifact verification; no source checkout writes; private log=%s",
            logpath,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    cli()
