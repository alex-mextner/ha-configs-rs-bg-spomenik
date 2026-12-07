#!/usr/bin/env python3
# Copyright (C) 2026 alex-mextner
"""Record the actual ARM64 ELF and GStreamer runtime installation closure."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
from pathlib import Path

_LOG = logging.getLogger(__name__)

PLUGINS = (
    "appsrc",
    "appsink",
    "h264parse",
    "aacparse",
    "avdec_aac",
    "avenc_aac",
    "audioconvert",
    "audioresample",
    "mpegtsmux",
    "flvmux",
    "urisourcebin",
    "parsebin",
    "souphttpsrc",
    "hlsdemux2",
    "qtdemux",
    "tsdemux",
    "queue",
    "typefind",
    "fakesink",
)


def checked(command: list[str]) -> str:
    """Read package/ELF metadata without executing the receiver."""
    return subprocess.check_output(command, text=True, timeout=15)  # noqa: S603


def linked_files(path: Path) -> tuple[str, list[Path]]:
    """List transitive loader dependencies for the trusted CI-built ELF."""
    listing = checked(["ldd", str(path)])
    if "not found" in listing:
        message = "Runtime dependency missing from the native build environment"
        raise RuntimeError(message)
    paths = [Path(match) for match in re.findall(r"(?:=> )?(/[^\s]+) \(", listing)]
    return listing, paths


def package_owner(path: Path) -> str:
    """Resolve merged-/usr aliases without guessing Debian package names."""
    candidates = [str(path), str(path.resolve())]
    if str(path).startswith("/usr/"):
        candidates.append(str(path)[4:])
    for candidate in candidates:
        process = subprocess.run(  # noqa: S603
            ["/usr/bin/dpkg-query", "--search", candidate],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if process.returncode == 0:
            for line in process.stdout.splitlines():
                match = re.fullmatch(
                    r"([a-z0-9][a-z0-9+.-]*(?::[a-z0-9-]+)?): (/.+)", line
                )
                if match and match[2] == candidate:
                    return match[1]
    message = "Unowned runtime dependency: " + str(path)
    raise RuntimeError(message)


def inputstream_dependencies(output: Path) -> tuple[dict, list[Path]]:
    """Record the private Kodi module with the same loader/package checks."""
    build = json.loads((output / "airplay-inputstream-build.json").read_text())
    root = output / "kodi-addon/inputstream.ha-airplay"
    libraries = [path for path in root.iterdir() if ".so" in path.name]
    if len(libraries) != 1:
        message = "Expected one private inputstream ELF"
        raise ValueError(message)
    library = libraries[0]
    sha256 = hashlib.sha256(library.read_bytes()).hexdigest()
    if sha256 != build["files"][library.name]["sha256"]:
        message = "Inputstream ELF build identity changed"
        raise ValueError(message)
    linked, dependencies = linked_files(library)
    return {
        "addon_id": build["addon_id"],
        "addon_version": build["addon_version"],
        "library": library.name,
        "sha256": sha256,
        "ldd": linked,
    }, dependencies


def record() -> None:
    """Persist plugin checks and exact runtime package versions beside the artifact."""
    output = Path(os.environ["UXPLAY_OUTPUT"])
    binary = output / "uxplay"
    _LOG.info("stage=elf_dependencies binary=uxplay")
    elf_listing, dependencies = linked_files(binary)
    inputstream, addon_dependencies = inputstream_dependencies(output)
    dependencies.extend(addon_dependencies)
    plugins = {}
    for name in PLUGINS:
        _LOG.info("stage=plugin_dependencies plugin=%s", name)
        listing = checked(["gst-inspect-1.0", name])
        match = re.search(r"^\s+Filename\s+(\S+)", listing, re.MULTILINE)
        if match is None:
            message = "GStreamer plugin filename absent: " + name
            raise RuntimeError(message)
        if name == "urisourcebin" and "parse-streams" not in listing:
            message = "The URI source lacks encoded-stream parsing support"
            raise RuntimeError(message)
        path = Path(match[1])
        linked, files = linked_files(path)
        dependencies.extend([path, *files])
        plugins[name] = {
            "path": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "ldd": linked,
        }
    owners = {package_owner(path) for path in dependencies}
    # TLS modules and the trust store are runtime inputs beyond ELF dependencies.
    owners.update({"avahi-daemon", "ca-certificates", "glib-networking"})
    _LOG.info("stage=package_receipt owners=%d plugins=%d", len(owners), len(plugins))
    packages = checked(
        ["dpkg-query", "-W", "-f=${binary:Package}\t${Version}\n", *sorted(owners)]
    )
    receipt = {
        "repository_commit": os.environ["GITHUB_SHA"],
        "native_binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "ldd": elf_listing,
        "plugins": plugins,
        "kodi_inputstream": inputstream,
        "runtime_packages": packages.splitlines(),
        "fixture_encoder_is_runtime_dependency": False,
        "runtime_deployed": False,
    }
    (output / "runtime-closure.json").write_text(json.dumps(receipt, indent=2) + "\n")


if __name__ == "__main__":
    from airplay_ci_logging import run

    raise SystemExit(run("airplay-runtime-closure", record))
