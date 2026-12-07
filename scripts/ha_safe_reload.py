#!/usr/bin/env python3
"""Validate Home Assistant before a bounded restart of its existing container."""

from __future__ import annotations

import argparse
import http.client
import importlib
import subprocess
import sys
from pathlib import Path

CONTAINER = "homeassistant-homeassistant-1"
HTTP_OK = 200
HTTP_REDIRECT = 300
MIN_QUOTED_TOKEN_LENGTH = 2
CHECK_TIMEOUT = 30
RESTART_TIMEOUT = 60


class ValidationError(RuntimeError):
    """A failed gate; the running Home Assistant must remain untouched."""


def validate_yaml(config_dir: Path) -> None:
    """Parse every package in one process, accepting HA-specific YAML tags."""
    try:
        yaml = importlib.import_module("yaml")
    except ImportError:
        # One fallback process for the entire batch, never one process per file.
        subprocess.run(  # noqa: S603 -- Fixed Docker argv; no shell or executable from input.
            [  # noqa: S607 -- Docker is resolved from the operator-managed PATH.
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
        except yaml.YAMLError as error:
            mark = getattr(error, "problem_mark", None)
            line = f" at line {mark.line + 1}" if mark is not None else ""
            message = f"{path.name}: YAML syntax invalid{line}"
            raise ValidationError(message) from None
    print(f"  YAML syntax valid ({len(files)} files).", flush=True)  # noqa: T201 -- CLI output is the public command interface.


def read_token(config_dir: Path) -> str:
    """Read only the existing HA_TOKEN; never execute or print the env file."""
    for raw_line in (config_dir / ".env").read_text(encoding="utf-8").splitlines():
        key, sep, value = raw_line.partition("=")
        if sep and key.strip() == "HA_TOKEN":
            token = value.strip()
            if (
                len(token) >= MIN_QUOTED_TOKEN_LENGTH
                and token[0] == token[-1]
                and token[0] in ("'", '"')
            ):
                token = token[1:-1]
            if token:
                return token
    message = "HA_TOKEN is missing; configuration check cannot run"
    raise ValidationError(message)


def validate_homeassistant(config_dir: Path) -> None:
    """Use the running core's supported check_config service; fail closed."""
    token = read_token(config_dir)
    connection = http.client.HTTPConnection("127.0.0.1", 8123, timeout=CHECK_TIMEOUT)
    try:
        connection.request(
            "POST",
            "/api/services/homeassistant/check_config",
            body=b"{}",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        status = connection.getresponse().status
        if not HTTP_OK <= status < HTTP_REDIRECT:
            message = f"Home Assistant check_config returned HTTP {status}"
            raise ValidationError(message)
    except (OSError, http.client.HTTPException) as error:
        # Do not expose headers, credentials, or potentially sensitive response bodies.
        message = f"Home Assistant check_config failed ({type(error).__name__})"
        raise ValidationError(message) from None
    finally:
        connection.close()
    print("  Home Assistant configuration check passed.", flush=True)  # noqa: T201 -- CLI output is the public command interface.


def run(config_dir: Path, *, restart: bool = True) -> None:
    """Validate configuration before optionally restarting the existing container."""
    print("Step 1/3: Checking YAML syntax...", flush=True)  # noqa: T201 -- CLI output is the public command interface.
    validate_yaml(config_dir)
    print("Step 2/3: Checking Home Assistant configuration...", flush=True)  # noqa: T201 -- CLI output is the public command interface.
    validate_homeassistant(config_dir)
    if not restart:
        print("Checks passed; no restart requested.", flush=True)  # noqa: T201 -- CLI output is the public command interface.
        return
    print("Step 3/3: Restarting Home Assistant...", flush=True)  # noqa: T201 -- CLI output is the public command interface.
    subprocess.run(  # noqa: S603 -- Fixed Docker argv; no shell or executable from input.
        [  # noqa: S607 -- Operator-managed Docker executable.
            "docker",
            "restart",
            CONTAINER,
        ],
        check=True,
        timeout=RESTART_TIMEOUT,
    )
    print("Home Assistant is restarting.", flush=True)  # noqa: T201 -- CLI output is the public command interface.


def main() -> int:
    """Parse the bounded validation/restart operation and report its outcome."""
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
        print(f"ABORTED: {error}", file=sys.stderr, flush=True)  # noqa: T201 -- CLI output is the public command interface.
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
