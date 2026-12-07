#!/usr/bin/env python3
# Copyright (C) 2026 alex-mextner
"""Publish one complete, checksummed native delivery directory from container CI."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

_LOG = logging.getLogger(__name__)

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
    "kodi_uri_policy.cpp",
    "kodi_uri_policy.h",
    "uxplay-kodi.patch",
    "receipt.json",
    "native-tests.log",
    "relay-process-tests.log",
    "avahi-config-check.json",
    "kodi-render-proof.json",
    "kodi-native-diagnostics.json",
    "mirror-timestamps-proof.json",
    "hls-timestamps-proof.json",
    "airplay-inputstream-build.json",
    "airplay-inputstream-source.tar.gz",
)


AVAHI_PATCH = "scripts/host/airplay/avahi-end0.conf.patch"

REPOSITORY_FILES = {
    "ha_airplay_receiver.py": "scripts/host/ha_airplay_receiver.py",
    "ha_host_airplay_intent.py": "scripts/host/ha_host_airplay_intent.py",
    "ha_host_airplay.py": "scripts/host/ha_host_airplay.py",
    "ha-airplay.service": "scripts/host/airplay/ha-airplay.service",
    AVAHI_PATCH: AVAHI_PATCH,
    "docs/airplay-receiver-operations.md": "docs/airplay-receiver-operations.md",
    "docs/uxplay-kodi-contract.md": "docs/uxplay-kodi-contract.md",
}
SOURCE_FILES = (
    "scripts/host/ha_host_airplay.py",
    "scripts/host/ha_host_airplay_intent.py",
    "scripts/host/ha_kodi_youtube_resolve.py",
    "scripts/host/ha_youtube_cast.py",
    "scripts/host/ha_youtube_cast_backend.py",
    "scripts/host/ha_youtube_cast_power.py",
    "scripts/host/ha_youtube_cast_prepare.py",
    "scripts/host/ha_youtube_cast_runtime.py",
    "scripts/host/ha_youtube_cast_upstream.py",
    "scripts/host/ha_youtube_cast_websocket.py",
    "scripts/ci/airplay_ci_logging.py",
    "scripts/ci/airplay-inputstream-source.json",
    "scripts/ci/build_airplay_inputstream.py",
    "scripts/host/airplay/kodi-inputstream.patch",
    "scripts/host/airplay/kodi-inputstream-addon.xml.in",
    "scripts/host/airplay/kodi-inputstream-settings.xml",
    "scripts/ci/package_airplay_artifact.py",
    "scripts/ci/prepare_airplay_eld_fixture.py",
    "scripts/ci/record_airplay_runtime.py",
    "scripts/ci/uxplay-kodi-source.json",
    ".github/workflows/build-uxplay-kodi.yml",
    ".github/workflows/test-airplay-relay.yml",
    "tests/airplay/native_fixture.cpp",
    "tests/airplay/eld_encode.cpp",
    "tests/airplay/test_mux_callbacks.py",
    "tests/airplay/test_relay_native.py",
    "tests/airplay/test_hls_native.py",
    "tests/airplay/test_hls_uxplay.py",
    "tests/airplay/test_hls_auth.py",
    "tests/airplay/test_hls_fcup.py",
    "tests/airplay/test_mirror_live.py",
    "tests/airplay/test_mirror_timestamps.py",
    "tests/airplay/test_kodi_native.py",
    "tests/airplay/test_ipc_backpressure.py",
    "tests/airplay/test_native_guards.py",
    "tests/airplay/test_upstream_guards.py",
    "tests/airplay/test_uxplay_native.py",
    "tests/airplay/test_runtime_manifest.py",
    "tests/airplay_bridge/fixture_receiver.py",
    "tests/airplay_bridge/test_flv_receiver.py",
    "tests/kodi_fireplace/test_airplay_bridge.py",
    "tests/kodi_fireplace/test_airplay_coordinator.py",
    "tests/airplay_bridge/test_receiver_process.py",
    "tests/airplay_bridge/test_script_logs.py",
    "LICENSE",
    "scripts/ci/__init__.py",
)
REPOSITORY_FILES.update({"source/" + name: name for name in SOURCE_FILES})
REQUIRED += tuple(REPOSITORY_FILES)


def retain_failure_snapshots(output: Path, bundle: Path) -> None:
    """Seal failed-render transport captures without requiring failure on success."""
    for name in ("kodi-failure-retained.ts", "kodi-failure-retained.flv"):
        snapshot = output / name
        if snapshot.is_file():
            shutil.copy2(snapshot, bundle / snapshot.name)


def retain_inputstream(output: Path, bundle: Path, missing: list[str]) -> dict:
    """Seal the private addon files and their explicit fixed installation paths."""
    root = "kodi-addon/inputstream.ha-airplay"
    receipt_path = output / "airplay-inputstream-build.json"
    if not receipt_path.is_file():
        missing.append(root)
        return {}
    receipt = json.loads(receipt_path.read_text())
    if (
        receipt.get("addon_id") != "inputstream.ha-airplay"
        or receipt.get("repository_commit") != os.environ["GITHUB_SHA"]
    ):
        message = "Inputstream build identity mismatch"
        raise ValueError(message)
    files = receipt["files"]
    libraries = [
        name
        for name in files
        if re.fullmatch(r"inputstream\.ha-airplay\.so(?:\.[0-9]+)*", name)
    ]
    if len(libraries) != 1 or set(files) != {
        "addon.xml",
        "resources/settings.xml",
        "LICENSE.md",
        *libraries,
    }:
        message = "Unexpected private addon file set"
        raise ValueError(message)
    installs = {}
    for name, identity in files.items():
        relative = root + "/" + name
        source = output / relative
        if (
            source.is_symlink()
            or not source.is_file()
            or hashlib.sha256(source.read_bytes()).hexdigest() != identity["sha256"]
        ):
            message = "Inputstream file identity mismatch"
            raise ValueError(message)
        target = bundle / relative
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(source, target)
        installs[relative] = {
            "path": "/home/ultra/.kodi/addons/inputstream.ha-airplay/" + name,
            "mode": "0644",
        }
    return installs


def package() -> None:
    """Fail a successful build if any reviewed source or proof is missing."""
    output = Path(os.environ["UXPLAY_OUTPUT"])
    bundle = output / "artifact"
    bundle.mkdir(mode=0o700, exist_ok=True)
    receipt_path = output / "receipt.json"
    receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
    verified = receipt.get("status") == "native-callback-contract-verified"
    missing = []
    repository = Path(__file__).resolve().parents[2]
    for relative in REQUIRED:
        _LOG.info("stage=package file=%s", relative)
        source = (
            repository / REPOSITORY_FILES[relative]
            if relative in REPOSITORY_FILES
            else output / relative
        )
        if not source.is_file():
            missing.append(relative)
            continue
        target = bundle / relative
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(source, target)
    retain_failure_snapshots(output, bundle)
    inputstream_installs = retain_inputstream(output, bundle, missing)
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
        "native_to_http_verified": receipt.get("native_to_http_verified", False),
        "relay_process_contract_verified": receipt.get(
            "relay_process_contract_verified", False
        ),
        "mirror_live_first_frame_verified": receipt.get(
            "mirror_live_first_frame_verified", False
        ),
        "kodi_rendered_first_frame_verified": receipt.get(
            "kodi_rendered_first_frame_verified", False
        ),
        "hls_lifecycle_verified": receipt.get("hls_lifecycle_verified", False),
        "hls_native_to_http_verified": receipt.get(
            "hls_native_to_http_verified", False
        ),
        "framed_transport_verified": receipt.get("framed_transport_verified", False),
        "mirror_source_timestamps_verified": receipt.get(
            "mirror_source_timestamps_verified", False
        ),
        "hls_source_timestamps_verified": receipt.get(
            "hls_source_timestamps_verified", False
        ),
        "kodi_inputstream_verified": receipt.get("kodi_inputstream_verified", False),
        "deployment_approved": False,
        "install_files": {
            "uxplay": {"path": "/opt/ha-airplay/uxplay", "mode": "0755"},
            "ha_airplay_receiver.py": {
                "path": "/opt/ha-airplay/ha_airplay_receiver.py",
                "mode": "0644",
            },
            "ha_host_airplay_intent.py": {
                "path": "/home/ultra/.local/bin/ha_host_airplay_intent.py",
                "mode": "0644",
            },
            "ha_host_airplay.py": {
                "path": "/home/ultra/.local/bin/ha_host_airplay.py",
                "mode": "0644",
            },
            "ha-airplay.service": {
                "path": "/etc/systemd/system/ha-airplay.service",
                "mode": "0644",
            },
        },
        "external_contracts": [
            (
                "authenticated POST /kodi/airplay with distinct media ownership "
                "and power admission"
            )
        ],
        "complete": not missing,
        "missing": missing,
        "files": files,
    }
    manifest["install_files"].update(inputstream_installs)
    (bundle / "artifact-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n"
    )
    if verified and missing:
        message = "Verified native artifact is incomplete: " + ", ".join(missing)
        raise RuntimeError(message)


def seal() -> None:
    """Hash the complete directory after automatic script logs have been flushed."""
    output = Path(os.environ["UXPLAY_OUTPUT"])
    bundle = output / "artifact"
    path = bundle / "artifact-manifest.json"
    if not path.exists():
        return
    logs = bundle / "script-logs"
    logs.mkdir(mode=0o700, exist_ok=True)
    for name in (
        "airplay-eld-source",
        "airplay-inputstream-build",
        "airplay-runtime-closure",
        "airplay-package",
    ):
        source = output / "script-logs" / (name + ".log")
        if source.is_file():
            shutil.copy2(source, logs / source.name)
    manifest = json.loads(path.read_text())
    manifest["files"] = {
        str(file.relative_to(bundle)): hashlib.sha256(file.read_bytes()).hexdigest()
        for file in sorted(bundle.rglob("*"))
        if file.is_file() and file != path
    }
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    _LOG.info(
        "stage=sealed files=%d complete=%s",
        len(manifest["files"]),
        manifest["complete"],
    )


if __name__ == "__main__":
    from airplay_ci_logging import run

    status = run("airplay-package", package)
    sealed = run("airplay-package-seal", seal)
    raise SystemExit(status or sealed)
