# Copyright (C) 2026 alex-mextner
"""Build the isolated AirPlay inputstream on the hosted ARM64 runner."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import shutil
import subprocess
import tarfile
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PIN = ROOT / "scripts/ci/airplay-inputstream-source.json"
INPUTS = ROOT / "scripts/host/airplay"
ADDON_ID = "inputstream.ha-airplay"
_LOG = logging.getLogger(__name__)


def digest(path: Path) -> str:
    """Bind every source and installed byte to the build receipt."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(*arguments: str, cwd: Path | None = None) -> None:
    """Use bounded stages inside the hosted workflow."""
    subprocess.run(arguments, cwd=cwd, check=True, timeout=600)  # noqa: S603 - fixed hosted build stages.


def metadata(arguments: list[str], *, text: bool = True) -> str:
    """Inspect fixed metadata tools and the trusted CI-built library."""
    return subprocess.check_output(arguments, text=text, timeout=15)  # noqa: S603


def download_archives(output: Path, pin: dict) -> list[Path]:
    """Verify official Debian archives before any extraction."""
    archives = output / "inputstream-source-archives"
    archives.mkdir(mode=0o700)
    paths = []
    for entry in pin["archives"]:
        with urllib.request.urlopen(entry["url"], timeout=30) as response:  # noqa: S310 - pinned official URL and digest.
            raw = response.read(entry["bytes"] + 1)
        if (
            len(raw) != entry["bytes"]
            or hashlib.sha256(raw).hexdigest() != entry["sha256"]
        ):
            message = "Inputstream source archive identity mismatch"
            raise ValueError(message)
        path = archives / entry["name"]
        path.write_bytes(raw)
        paths.append(path)
    return paths


def extract(archive: Path, target: Path, root: str, pin: dict) -> None:
    """Accept bounded regular source members inside their expected root."""
    with tarfile.open(archive, "r:xz") as source:
        entries = source.getmembers()
        if len(entries) > pin["max_entries"]:
            message = "Inputstream source entry limit exceeded"
            raise ValueError(message)
        if sum(entry.size for entry in entries) > pin["max_expanded_bytes"]:
            message = "Inputstream source expansion limit exceeded"
            raise ValueError(message)
        for entry in entries:
            parts = Path(entry.name).parts
            if not parts or parts[0] != root or ".." in parts:
                message = "Unexpected inputstream source path"
                raise ValueError(message)
            if not (entry.isfile() or entry.isdir()):
                message = "Unexpected inputstream source member type"
                raise ValueError(message)
        source.extractall(target, filter="data")


def prepare_source(output: Path, archives: list[Path], pin: dict) -> Path:
    """Apply pinned Debian compatibility patches and the private source diff."""
    parent = output / "inputstream-build-source"
    parent.mkdir(mode=0o700)
    extract(archives[1], parent, pin["source_root"], pin)
    tree = parent / pin["source_root"]
    extract(archives[2], tree, "debian", pin)
    series = (tree / "debian/patches/series").read_text().splitlines()
    if series != pin["debian_patches"]:
        message = "Inputstream Debian patch order changed"
        raise ValueError(message)
    for name in series:
        run(
            "patch",
            "--batch",
            "--fuzz=0",
            "-p1",
            "-i",
            str(tree / "debian/patches" / name),
            cwd=tree,
        )
    for relative, expected in pin["inspected_after_debian"].items():
        if digest(tree / relative) != expected:
            message = "Inspected inputstream source mismatch: " + relative
            raise ValueError(message)
    run(
        "patch",
        "--batch",
        "--fuzz=0",
        "-p1",
        "-i",
        str(INPUTS / "kodi-inputstream.patch"),
        cwd=tree,
    )
    private = tree / ADDON_ID
    private.mkdir()
    shutil.copy2(INPUTS / "kodi-inputstream-addon.xml.in", private / "addon.xml.in")
    return tree


def build(tree: Path, output: Path) -> Path:
    """Use system FFmpeg and the installed Kodi SDK, never another FFmpeg."""
    run(
        "pkg-config",
        "--exists",
        "libavcodec >= 61.3.100",
        "libavformat >= 61.1.100",
        "libavfilter >= 10.1.100",
        "libavutil >= 59.8.100",
        "libswscale >= 8.1.100",
        "libswresample >= 5.1.100",
        "libpostproc >= 58.1.100",
    )
    directory = output / "inputstream-build"
    run(
        "cmake",
        "-S",
        str(tree),
        "-B",
        str(directory),
        "-G",
        "Ninja",
        "-DCMAKE_BUILD_TYPE=Release",
        "-DBUILD_SHARED_LIBS=ON",
        "-DENABLE_INTERNAL_FFMPEG=OFF",
        "-DUSE_LTO=0",
    )
    run("cmake", "--build", str(directory), "--parallel", "2")
    return directory


def generated_addon(build_dir: Path, pin: dict) -> tuple[Path, str]:
    """Read the generated SDK identity and its actual library filename."""
    matches = []
    for path in build_dir.rglob("addon.xml"):
        addon = ET.fromstring(path.read_bytes())  # noqa: S314 - own SDK-generated descriptor.
        if addon.get("id") == ADDON_ID:
            matches.append((path, addon))
    if len(matches) != 1:
        message = "Expected one generated private addon descriptor"
        raise ValueError(message)
    path, addon = matches[0]
    if addon.get("version") != pin["addon_version"]:
        message = "Private inputstream version mismatch"
        raise ValueError(message)
    extension = addon.find("extension[@point='kodi.inputstream']")
    library = extension.get("library_linux", "") if extension is not None else ""
    if not library or Path(library).name != library or "@" in library:
        message = "Invalid generated inputstream library name"
        raise ValueError(message)
    if addon.find("extension[@point='xbmc.service']") is not None:
        message = "Private inputstream must not register a background service"
        raise ValueError(message)
    return path, library


def stage_addon(build_dir: Path, tree: Path, output: Path, pin: dict) -> Path:
    """Make a self-contained Kodi addon without symlink dependencies."""
    descriptor, library_name = generated_addon(build_dir, pin)
    candidates = [
        path
        for path in build_dir.rglob(library_name)
        if path.is_file() and not path.is_symlink()
    ]
    if len(candidates) != 1:
        message = "Expected one built inputstream library"
        raise ValueError(message)
    header = metadata(["/usr/bin/readelf", "-h", str(candidates[0])], text=True)
    if "AArch64" not in header:
        message = "Inputstream library is not ARM64"
        raise ValueError(message)
    addon = output / "kodi-addon" / ADDON_ID
    (addon / "resources").mkdir(parents=True)
    shutil.copy2(descriptor, addon / "addon.xml")
    shutil.copy2(candidates[0], addon / library_name)
    shutil.copy2(
        INPUTS / "kodi-inputstream-settings.xml", addon / "resources/settings.xml"
    )
    shutil.copy2(tree / "LICENSE.md", addon / "LICENSE.md")
    for path in addon.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    addon.chmod(0o755)
    return addon


def source_bundle(output: Path, archives: list[Path]) -> None:
    """Include complete source archives and private build inputs beside the ELF."""
    paths = [
        PIN,
        Path(__file__).resolve(),
        *(
            INPUTS / name
            for name in (
                "kodi-inputstream.patch",
                "kodi-inputstream-addon.xml.in",
                "kodi-inputstream-settings.xml",
            )
        ),
    ]
    with tarfile.open(output / "airplay-inputstream-source.tar.gz", "w:gz") as bundle:
        for path in archives:
            bundle.add(path, arcname="archives/" + path.name, recursive=False)
        for path in paths:
            bundle.add(
                path,
                arcname="repository/" + str(path.relative_to(ROOT)),
                recursive=False,
            )


def receipt(output: Path, addon: Path, pin: dict) -> None:
    """Record exact loader inputs without asserting successful playback."""
    files = {
        str(path.relative_to(addon)): {
            "sha256": digest(path),
            "bytes": path.stat().st_size,
        }
        for path in addon.rglob("*")
        if path.is_file()
    }
    library = next(path for path in addon.iterdir() if ".so" in path.name)
    result = {
        "schema": 1,
        "status": "built-not-yet-playback-verified",
        "repository_commit": os.environ["GITHUB_SHA"],
        "addon_id": ADDON_ID,
        "addon_version": pin["addon_version"],
        "source_pin_sha256": digest(PIN),
        "patch_sha256": digest(INPUTS / "kodi-inputstream.patch"),
        "source_bundle_sha256": digest(output / "airplay-inputstream-source.tar.gz"),
        "files": files,
        "elf_dynamic": metadata(["/usr/bin/readelf", "-d", str(library)], text=True),
        "elf_version_requirements": metadata(
            ["/usr/bin/readelf", "--version-info", str(library)], text=True
        ),
        "runtime_libraries": metadata(["/usr/bin/ldd", str(library)], text=True),
        "ordinary_inputstream_modified": False,
        "timeshift_enabled": False,
    }
    (output / "airplay-inputstream-build.json").write_text(
        json.dumps(result, indent=2) + "\n"
    )
    _LOG.info("stage=inputstream_built addon=%s files=%d", ADDON_ID, len(files))


def main() -> None:
    """Build only on the established GitHub-hosted ARM64 workflow."""
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or platform.machine() != "aarch64"
    ):
        message = "Inputstream build requires the hosted ARM64 workflow"
        raise RuntimeError(message)
    output = Path(os.environ["UXPLAY_OUTPUT"]).resolve()
    pin = json.loads(PIN.read_text())
    archives = download_archives(output, pin)
    tree = prepare_source(output, archives, pin)
    directory = build(tree, output)
    addon = stage_addon(directory, tree, output, pin)
    source_bundle(output, archives)
    receipt(output, addon, pin)


if __name__ == "__main__":
    from airplay_ci_logging import run as logged_run

    raise SystemExit(logged_run("airplay-inputstream-build", main))
