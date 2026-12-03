#!/usr/bin/env python3
# Copyright (c) 2026 Alex Mextner
"""Complement gitleaks with ESPHome field and generated-artifact checks on Git blobs."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
from pathlib import Path

if __package__:
    from .esphome_security import (
        MAX_FILE_BYTES,
        PolicyError,
        RunLog,
        forbidden_artifact,
        inspect_yaml,
    )
else:
    from esphome_security import (
        MAX_FILE_BYTES,
        PolicyError,
        RunLog,
        forbidden_artifact,
        inspect_yaml,
    )


def git_output(repo: Path, *args: str) -> bytes:
    """Read Git metadata or blobs, withholding subprocess diagnostics."""
    executable = shutil.which("git")
    if executable is None:
        message = "Git is required"
        raise PolicyError(message)
    result = subprocess.run(  # noqa: S603 - fixed Git verbs, no shell or credential args.
        [executable, "-C", str(repo), *args],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        message = f"Git {args[0]} failed with rc={result.returncode}; output omitted"
        raise PolicyError(message)
    return result.stdout


def check(repo: Path, *, tracked: bool, log: RunLog) -> int:
    """Check the staged snapshot, never substitute unstaged working files."""
    names = (
        None
        if tracked
        else set(
            git_output(
                repo, "diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z"
            ).split(b"\0")
        )
    )
    failures = 0
    checked = 0
    for record in git_output(repo, "ls-files", "--stage", "-z").split(b"\0"):
        if not record:
            continue
        metadata, raw_name = record.split(b"\t", 1)
        mode, object_id, stage = metadata.split()
        if stage != b"0":
            message = "Unmerged index must be resolved before scanning"
            raise PolicyError(message)
        if names is not None and raw_name not in names:
            continue
        name = os.fsdecode(raw_name)
        if forbidden_artifact(name):
            log.event(f"{name!r}: forbidden artifact; content not read")
            failures += 1
            continue
        path = Path(name)
        if (
            not path.parts
            or path.parts[0] != "esphome"
            or path.suffix.lower() not in {".yaml", ".yml"}
        ):
            continue
        checked += 1
        if mode not in {b"100644", b"100755"}:
            log.event(f"{name!r}: ESPHome YAML must be a regular tracked file")
            failures += 1
            continue
        raw = git_output(repo, "cat-file", "blob", object_id.decode("ascii"))
        if len(raw) > MAX_FILE_BYTES:
            log.event(f"{name!r}: YAML exceeds the file size limit")
            failures += 1
            continue
        try:
            inspect_yaml(raw)
        except PolicyError as error:
            log.event(f"{name!r}: {error}")
            failures += 1
    log.event(f"Checked {checked} ESPHome YAML blobs; policy findings={failures}")
    return 1 if failures else 0


def main() -> int:
    """Run with automatic private logs and conservative failure handling."""
    os.umask(0o077)
    log = RunLog("esphome-guard")
    code = 0
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--repo", type=Path, default=Path.cwd())
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument(
            "--staged", action="store_true", help="Check staged changes (default)"
        )
        mode.add_argument(
            "--tracked", action="store_true", help="Check every tracked index entry"
        )
        args = parser.parse_args()
        code = check(args.repo, tracked=args.tracked, log=log)
    except PolicyError as error:
        log.event(f"Refused: {error}")
        code = 2
    except KeyboardInterrupt:
        log.event("Interrupted")
        code = 130
    except SystemExit as error:
        code = int(error.code or 0)
    except Exception as error:  # noqa: BLE001 - raw errors might contain staged secrets.
        log.event(f"Unexpected {type(error).__name__}; details withheld")
        code = 2
    finally:
        log.finish(code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
