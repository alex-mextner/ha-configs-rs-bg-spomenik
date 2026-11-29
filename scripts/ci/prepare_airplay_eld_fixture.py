#!/usr/bin/env python3
"""Fetch the pinned CI-only encoder source used to generate real AAC-ELD."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tarfile
import urllib.request
from pathlib import Path

_LOG = logging.getLogger(__name__)


def prepare() -> None:
    """Retain and verify the complete original source, then add a test-only target."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        message = "AAC-ELD fixture preparation is hosted-CI only"
        raise RuntimeError(message)
    output = Path(os.environ["UXPLAY_OUTPUT"])
    manifest = json.loads(Path("scripts/ci/uxplay-kodi-source.json").read_text())
    pin = manifest["fixture_encoder"]["archive"]
    expected = (
        "https://codeload.github.com/mstorsjo/fdk-aac/tar.gz/"
        + manifest["fixture_encoder"]["commit"]
    )
    if pin["url"] != expected:
        message = "Unexpected encoder source origin"
        raise ValueError(message)
    _LOG.info("stage=download source=fdk-aac expected_bytes=%d", pin["bytes"])
    with urllib.request.urlopen(pin["url"], timeout=30) as response:  # noqa: S310 - exact HTTPS origin above.
        raw = response.read(pin["bytes"] + 1)
    if len(raw) != pin["bytes"] or hashlib.sha256(raw).hexdigest() != pin["sha256"]:
        message = "AAC-ELD fixture archive digest mismatch"
        raise ValueError(message)
    archive = output / "fdk-aac-fixture-source.tar.gz"
    archive.write_bytes(raw)
    _LOG.info(
        "stage=verified source=fdk-aac bytes=%d sha256=%s", len(raw), pin["sha256"]
    )
    source = output / "fixture-source"
    source.mkdir(mode=0o700)
    with tarfile.open(archive) as bundle:
        entries = bundle.getmembers()
        if (
            len(entries) > pin["max_entries"]
            or sum(item.size for item in entries) > pin["max_expanded_bytes"]
        ):
            message = "AAC-ELD fixture archive expansion limit"
            raise ValueError(message)
        for item in entries:
            parts = Path(item.name).parts
            if (
                not parts
                or parts[0] != pin["root"]
                or ".." in parts
                or not (item.isfile() or item.isdir())
            ):
                message = "Unsafe AAC-ELD fixture archive entry"
                raise ValueError(message)
        bundle.extractall(source, filter="data")
    _LOG.info("stage=extracted source=fdk-aac entries=%d", len(entries))
    tree = output / "source" / manifest["archive"]["root"]
    encoder = (source / pin["root"]).resolve()
    driver = Path("tests/airplay/eld_encode.cpp").resolve()
    with (tree / "CMakeLists.txt").open("a") as cmake:
        cmake.write("\nset(BUILD_SHARED_LIBS OFF)\n")
        cmake.write(
            'add_subdirectory("' + str(encoder) + '" fdk-fixture EXCLUDE_FROM_ALL)\n'
        )
        cmake.write('add_executable(uxplay-eld-fixture "' + str(driver) + '")\n')
        cmake.write("target_link_libraries(uxplay-eld-fixture PRIVATE fdk-aac)\n")


if __name__ == "__main__":
    from airplay_ci_logging import run

    raise SystemExit(run("airplay-eld-source", prepare))
