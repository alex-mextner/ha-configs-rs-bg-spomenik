"""Private automatic diagnostics for the bounded AirPlay CI scripts."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable


def _failure(logger: logging.Logger, error: Exception) -> None:
    logger.error("stage=failed error_class=%s", type(error).__name__)
    for frame in traceback.extract_tb(error.__traceback__):
        logger.error(
            "frame file=%s line=%d function=%s",
            Path(frame.filename).name,
            frame.lineno,
            frame.name,
        )


def run(task: str, operation: Callable[[], None]) -> int:
    """Keep terminal progress and a private log, including sanitized failures."""
    started = time.monotonic()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    folder = Path(tempfile.mkdtemp(prefix=f"{task}-{stamp}-", dir="/tmp"))
    path = folder / "run.log"
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    file_log = logging.FileHandler(path, encoding="utf-8")
    console = logging.StreamHandler(sys.stderr)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[console, file_log],
        force=True,
    )
    logger = logging.getLogger(task)
    logger.info("stage=start task=%s log=%s", task, path)
    status = 0
    try:
        operation()
    except KeyboardInterrupt:
        status = 130
        logger.info("stage=interrupted")
    except Exception as error:  # noqa: BLE001 - report only sanitized frames, never raw exceptions or command arguments.
        status = (
            error.returncode if isinstance(error, subprocess.CalledProcessError) else 1
        )
        if status < 0:
            status = 128 - status
        _failure(logger, error)
    finally:
        logger.info(
            "stage=complete rc=%d elapsed=%.3fs log=%s",
            status,
            time.monotonic() - started,
            path,
        )
        file_log.flush()
        output = os.environ.get("UXPLAY_OUTPUT")
        if output and Path(output).is_dir():
            destination = Path(output) / "script-logs"
            destination.mkdir(mode=0o700, exist_ok=True)
            shutil.copy2(path, destination / (task + ".log"))
        file_log.close()
        logging.getLogger().removeHandler(file_log)
    return status
