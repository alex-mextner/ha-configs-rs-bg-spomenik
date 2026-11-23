#!/usr/bin/env python3
"""Validate Home Assistant before a bounded restart of its existing container."""

from __future__ import annotations

import argparse
import http.client
import importlib
import json
import subprocess
import sys
from pathlib import Path

CONTAINER = "homeassistant-homeassistant-1"
CHECK_TIMEOUT = 30
RESTART_TIMEOUT = 330
HTTP_SUCCESS_MIN = 200
HTTP_SUCCESS_END = 300
MAX_CHECK_RESPONSE = 1024 * 1024


class ValidationError(RuntimeError):
    """A failed gate; the running Home Assistant must remain untouched."""


def validate_yaml(config_dir: Path) -> None:
    """Parse every package in one process, accepting HA-specific YAML tags."""
    try:
        yaml = importlib.import_module("yaml")
    except ImportError:
        # One fallback process for the entire batch, never one process per file.
        subprocess.run(  # noqa: S603 - fixed existing local configuration check.
            [  # noqa: S607 - existing fixed operator Docker command.
                "docker",
                "exec",
                CONTAINER,
                "python3",
                "/config/scripts/ha_safe_reload.py",
                "--yaml-only",
                "/config",
            ],
            check=True,
            timeout=CHECK_TIMEOUT,
        )
        return
    files = sorted((config_dir / "packages").glob("*.yaml"))
    if (config_dir / "configuration.yaml").exists():
        files.insert(0, config_dir / "configuration.yaml")
    if not files:
        message = "No YAML configuration files found"
        raise ValidationError(message)
    for path in files:
        try:
            with path.open(encoding="utf-8") as handle:
                # Compose validates syntax without resolving !secret / !include.
                yaml.compose(handle, Loader=yaml.SafeLoader)
        except (yaml.YAMLError, UnicodeError) as error:
            mark = getattr(error, "problem_mark", None)
            line = f" at line {mark.line + 1}" if mark is not None else ""
            message = f"{path.name}: YAML syntax invalid{line}"
            raise ValidationError(message) from None
    print(f"  YAML syntax valid ({len(files)} files).", flush=True)  # noqa: T201 - existing operator CLI.


def read_token(_config_dir: Path) -> str:
    """Use the same home credential reader as the installed event collector."""
    sys.path.insert(0, str(Path(__file__).resolve().parent / "host"))
    try:
        common = importlib.import_module("ha_smart_home_common")
        return common.ha_token()
    except (OSError, ValueError, RuntimeError):
        message = "HA_TOKEN is missing; configuration check cannot run"
        raise ValidationError(message) from None


def check_result(raw: bytes) -> None:
    """Require the supported validator's explicit success without exposing its body."""
    try:
        data = json.loads(raw) if len(raw) <= MAX_CHECK_RESPONSE else None
    except (ValueError, UnicodeError):
        data = None
    if not (
        isinstance(data, dict)
        and data.get("result") == "valid"
        and "errors" in data
        and data["errors"] in (None, "")
    ):
        message = "Home Assistant configuration was not explicitly validated"
        raise ValidationError(message)


def validate_homeassistant(config_dir: Path) -> None:
    """Require the running core's explicit configuration validation result."""
    token = read_token(config_dir)
    connection = http.client.HTTPConnection("127.0.0.1", 8123, timeout=CHECK_TIMEOUT)
    try:
        connection.request(
            "POST",
            "/api/config/core/check_config",
            body=b"{}",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        status = response.status
        if not HTTP_SUCCESS_MIN <= status < HTTP_SUCCESS_END:
            message = f"Home Assistant check_config returned HTTP {status}"
            raise ValidationError(message)
        check_result(response.read(MAX_CHECK_RESPONSE + 1))
    except (OSError, http.client.HTTPException) as error:
        # Do not expose headers, credentials, or potentially sensitive response bodies.
        message = f"Home Assistant check_config failed ({type(error).__name__})"
        raise ValidationError(message) from None
    finally:
        connection.close()
    print("  Home Assistant configuration check passed.", flush=True)  # noqa: T201 - existing operator CLI.


def run(config_dir: Path, *, restart: bool = True) -> None:
    """Preserve both validation gates before entering scoped maintenance."""
    print("Step 1/3: Checking YAML syntax...", flush=True)  # noqa: T201 - existing operator CLI.
    validate_yaml(config_dir)
    print("Step 2/3: Checking Home Assistant configuration...", flush=True)  # noqa: T201 - existing operator CLI.
    validate_homeassistant(config_dir)
    if not restart:
        print("Checks passed; no restart requested.", flush=True)  # noqa: T201 - existing operator CLI.
        return
    print("Step 3/3: Restarting Home Assistant...", flush=True)  # noqa: T201 - existing operator CLI.
    subprocess.run(  # noqa: S603 - fixed helper adjacent to this installed script.
        [
            str(Path(sys.executable).resolve()),
            str(
                Path(__file__).resolve().parent
                / "host"
                / "ha_smart_home_maintenance.py"
            ),
            "--container",
            CONTAINER,
        ],
        check=True,
        timeout=RESTART_TIMEOUT,
    )
    print("Home Assistant reports RUNNING.", flush=True)  # noqa: T201 - existing operator CLI.


def main() -> int:
    """Run the existing operator CLI with bounded fail-closed checks."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--yaml-only", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.yaml_only is not None:
            # The HA image must provide PyYAML; do not recursively try Docker.
            importlib.import_module("yaml")
            validate_yaml(args.yaml_only)
        else:
            run(Path(__file__).resolve().parent.parent, restart=not args.check_only)
    except (ValidationError, OSError, ImportError, subprocess.SubprocessError) as error:
        print(f"FAILED: {error}", file=sys.stderr, flush=True)  # noqa: T201 - existing operator CLI.
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
