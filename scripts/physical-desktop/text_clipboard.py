# ruff: noqa: INP001 - path-run standalone script outside a package
"""
Text-only access to the real Xwayland clipboard, without RDP's FUSE channel.

No clipboard contents or passwords are written to logs, files, or process arguments.
The desktop lock is checked before and after reads; locked access fails closed.
"""

import asyncio
import contextlib
import os
from pathlib import Path

MAX_TEXT_BYTES = 65536


class DesktopLockedError(PermissionError):
    """The existing desktop must be unlocked before clipboard access."""


def validate_text(text: object) -> str:
    """Return text if it is plain, NUL-free, and within the size limit."""
    if not isinstance(text, str) or "\0" in text:
        msg = "Clipboard accepts plain text only"
        raise ValueError(msg)
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        msg = "Clipboard text exceeds 64 KiB"
        raise ValueError(msg)
    return text


async def read_bounded(stream: asyncio.StreamReader, limit: int) -> bytes:
    """Read at most limit bytes, one extra to detect overflow."""
    chunks = bytearray()
    while data := await stream.read(min(8192, limit + 1 - len(chunks))):
        chunks.extend(data)
        if len(chunks) > limit:
            msg = "Clipboard response exceeds size limit"
            raise ValueError(msg)
    return bytes(chunks)


async def capture(*args: str, limit: int = MAX_TEXT_BYTES) -> bytes:
    """Run a fixed command and return its bounded stdout."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(4):
            data = await read_bounded(proc.stdout, limit)
            if len(data) > limit:
                msg = "Clipboard response exceeds size limit"
                raise ValueError(msg)
            if await proc.wait():
                msg = "Desktop clipboard operation unavailable"
                raise RuntimeError(msg)
            return data
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


class DesktopClipboard:
    """Lock-aware text clipboard backed by xclip on the real desktop."""

    def __init__(self, executable: Path) -> None:
        """Remember the xclip executable and start without a selection owner."""
        self.executable = executable
        self._owner = None
        self._mutex = asyncio.Lock()
        self.operation_timeout = 8

    async def locked(self) -> bool:
        """Return whether the desktop screen saver is active."""
        status = await capture(
            "/usr/bin/gdbus",
            "call",
            "--session",
            "--dest",
            "org.gnome.ScreenSaver",
            "--object-path",
            "/org/gnome/ScreenSaver",
            "--method",
            "org.gnome.ScreenSaver.GetActive",
            limit=256,
        )
        if status.strip() not in (b"(true,)", b"(false,)"):
            msg = "Cannot determine desktop lock state"
            raise RuntimeError(msg)
        return status.strip() == b"(true,)"

    async def _environment(self) -> dict[str, str]:
        raw = await capture(
            "/usr/bin/systemctl", "--user", "show-environment", limit=262144
        )
        env = dict(os.environ)
        for line in raw.decode().splitlines():
            key, sep, value = line.partition("=")
            if sep and key in ("DISPLAY", "XAUTHORITY"):
                env[key] = value
        if not env.get("DISPLAY") or not env.get("XAUTHORITY"):
            msg = "Real desktop display is not ready"
            raise RuntimeError(msg)
        return env

    async def _read(self, env: dict[str, str] | None = None) -> str:
        if env is None:
            env = await self._environment()
        proc = await asyncio.create_subprocess_exec(
            str(self.executable),
            "-selection",
            "clipboard",
            "-out",
            "-target",
            "UTF8_STRING",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(4):
                data = await read_bounded(proc.stdout, MAX_TEXT_BYTES)
                if len(data) > MAX_TEXT_BYTES:
                    msg = "Clipboard text exceeds 64 KiB"
                    raise ValueError(msg)
                if await proc.wait():
                    msg = "Clipboard does not contain readable text"
                    raise RuntimeError(msg)
                return validate_text(data.decode("utf-8"))
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def _write(self, text: str) -> None:
        env = await self._environment()
        if await self.locked():
            raise DesktopLockedError
        proc = await asyncio.create_subprocess_exec(
            str(self.executable),
            "-selection",
            "clipboard",
            "-in",
            "-quiet",
            "-target",
            "UTF8_STRING",
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            proc.stdin.write(text.encode("utf-8"))
            await asyncio.wait_for(proc.stdin.drain(), 3)
            proc.stdin.close()
            await proc.stdin.wait_closed()
            # xclip owns the selection until it is replaced. It must stay alive.
            for _ in range(10):
                await asyncio.sleep(0.03)
                if proc.returncode is not None:
                    msg = "Clipboard writer failed"
                    raise RuntimeError(msg)  # noqa: TRY301 - raise inside try triggers cleanup
                # Until xclip owns the selection the previous content (an image,
                # nothing, or oversized text) is what a read sees; keep waiting.
                with contextlib.suppress(RuntimeError, ValueError):
                    if await self._read(env) == text:
                        break
            else:
                msg = "Clipboard ownership was not confirmed"
                raise RuntimeError(msg)  # noqa: TRY301 - raise inside try triggers cleanup
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        previous, self._owner = self._owner, proc
        if previous is not None and previous.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                previous.terminate()
            await previous.wait()

    async def get_text(self) -> str:
        """Return clipboard text unless the desktop is locked."""
        async with asyncio.timeout(self.operation_timeout):
            async with self._mutex:
                if await self.locked():
                    raise DesktopLockedError
                text = await self._read()
                if await self.locked():
                    raise DesktopLockedError
                return text

    async def set_text(self, text: str) -> None:
        """Replace clipboard text unless the desktop is locked."""
        validate_text(text)
        async with asyncio.timeout(self.operation_timeout):
            async with self._mutex:
                if await self.locked():
                    raise DesktopLockedError
                previous_owner = self._owner
                try:
                    await self._write(text)
                    if await self.locked():
                        raise DesktopLockedError  # noqa: TRY301 - raise inside try triggers cleanup
                except BaseException:
                    # The pending writer cleans itself up before ownership.
                    # Revoke only a new owner, never a pre-existing selection.
                    if self._owner is not previous_owner:
                        await self.close()
                    raise

    async def close(self) -> None:
        """Stop the process owning the selection."""
        if self._owner is not None and self._owner.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._owner.terminate()
            await self._owner.wait()
