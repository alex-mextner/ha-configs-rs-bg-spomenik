"""Exclude independent catalogue writers before they load durable state."""

from __future__ import annotations

import fcntl
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Self

if TYPE_CHECKING:
    from types import TracebackType


class CatalogInUseError(RuntimeError):
    """Another process already owns this catalogue's writer lease."""


class CatalogWriterLease:
    """Hold a nonblocking process lease until every catalogue writer stops."""

    def __init__(self, state_dir: str | Path) -> None:
        """Acquire before loading state; never replace or unlink the lock file."""
        directory = Path(state_dir)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / ".catalog-writer.lock"
        self._descriptor: int | None = None
        self._owner_pid = os.getpid()
        descriptor = os.open(
            self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600
        )
        try:
            self._acquire_file(descriptor)
        except BaseException:
            os.close(descriptor)
            raise
        self._descriptor = descriptor

    def _acquire_file(self, descriptor: int) -> None:
        """Validate the stable private lock inode and acquire it without waiting."""
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) & 0o077
        ):
            message = "catalog_lease_file_invalid"
            raise RuntimeError(message)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            message = "catalog_in_use"
            raise CatalogInUseError(message) from error
        linked = self.path.lstat()
        if (linked.st_dev, linked.st_ino) != (metadata.st_dev, metadata.st_ino):
            message = "catalog_lease_file_replaced"
            raise RuntimeError(message)

    def close(self) -> None:
        """Release once; a forked child must not unlock its parent's lease."""
        descriptor, self._descriptor = self._descriptor, None
        if descriptor is not None:
            try:
                if os.getpid() == self._owner_pid:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def __enter__(self) -> Self:
        """Enter an already-acquired lease."""
        if self._descriptor is None or os.getpid() != self._owner_pid:
            message = "catalog_lease_not_held"
            raise RuntimeError(message)
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        """Release on every importer exit, including failed RPC or SQL reads."""
        self.close()
