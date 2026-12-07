"""The desktop clipboard is text-only, bounded, and inaccessible while locked."""

import asyncio
import functools
import importlib.util
import secrets
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[2]


def load(name: str, path: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec, "Clipboard support is missing"
    assert spec.loader, "Clipboard support is missing"
    assert Path(spec.origin).is_file(), "Clipboard support is missing"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.cache
def clip_module() -> ModuleType:
    return load("text_clipboard", "scripts/physical-desktop/text_clipboard.py")


def clipboard_app(
    bridge: ModuleType,
    root: Path,
    peers: set[str],
    clipboard: AsyncMock,
    token: str | None = None,
) -> web.Application:
    """Build the bridge exactly as its entry point does: guard first, then routes."""
    app = bridge.create_app(root, peers, token=token)
    bridge.add_clipboard_routes(app, clipboard, clip_module().DesktopLockedError)
    return app


def test_unicode_text_and_limits() -> None:
    mod = clip_module()
    assert mod.validate_text("Привет 👌\nsecond line") == "Привет 👌\nsecond line"
    for invalid in (None, 42, "bad\0text", "я" * 40000):
        with pytest.raises(ValueError, match=r"plain text|64 KiB"):
            mod.validate_text(invalid)


@pytest.mark.asyncio
async def test_locked_desktop_never_reads_or_changes_clipboard() -> None:
    mod = clip_module()
    clipboard = mod.DesktopClipboard(Path("/missing/xclip"))
    clipboard.locked = AsyncMock(return_value=True)
    clipboard._read = AsyncMock()
    clipboard._write = AsyncMock()
    for operation in (clipboard.get_text(), clipboard.set_text("private")):
        with pytest.raises(mod.DesktopLockedError):
            await operation
    clipboard._read.assert_not_awaited()
    clipboard._write.assert_not_awaited()


@pytest.mark.asyncio
async def test_lock_during_read_does_not_disclose_old_text() -> None:
    mod = clip_module()
    clipboard = mod.DesktopClipboard(Path("/missing/xclip"))
    clipboard.locked = AsyncMock(side_effect=[False, True])
    clipboard._read = AsyncMock(return_value="must not leave the host")
    with pytest.raises(mod.DesktopLockedError):
        await clipboard.get_text()


@pytest.mark.asyncio
async def test_backend_clipboard_uses_only_trusted_peer_and_json(
    tmp_path: Path,
) -> None:
    bridge = load("clipboard_bridge", "scripts/chatgpt-native/bridge.py")
    clipboard = AsyncMock()
    clipboard.get_text.return_value = "Привет 👌"
    app = clipboard_app(bridge, tmp_path, {"127.0.0.1"}, clipboard)
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/clipboard")
        assert response.status == 200
        assert (await response.json())["text"] == "Привет 👌"
        assert response.headers["Cache-Control"] == "no-store"
        assert (
            await client.post("/clipboard", json={"text": "из телефона"})
        ).status == 200
        clipboard.set_text.assert_awaited_once_with("из телефона")
        assert (
            await client.post(
                "/clipboard",
                data='{"text":"CSRF"}',
                headers={"Content-Type": "text/plain"},
            )
        ).status == 415
        assert (
            await client.post("/clipboard", json={"text": "я" * 40000})
        ).status == 400
    app = clipboard_app(bridge, tmp_path, {"192.0.2.20"}, clipboard)
    async with TestClient(TestServer(app)) as client:
        assert (
            await client.get("/clipboard", headers={"X-Forwarded-For": "192.0.2.20"})
        ).status == 403


@pytest.mark.asyncio
async def test_clipboard_routes_need_the_per_install_token(tmp_path: Path) -> None:
    mod = clip_module()
    bridge = load("clipboard_bridge", "scripts/chatgpt-native/bridge.py")
    token = secrets.token_urlsafe(24)
    clipboard = AsyncMock()
    clipboard.get_text.return_value = "secret text"
    app = clipboard_app(bridge, tmp_path, {"127.0.0.1"}, clipboard, token=token)
    async with TestClient(TestServer(app)) as client:
        for headers in ({}, {bridge.TOKEN_HEADER: secrets.token_urlsafe(24)}):
            response = await client.get("/clipboard", headers=headers)
            assert response.status == 403
            assert "secret text" not in await response.text()
            assert (
                await client.post("/clipboard", json={"text": "x"}, headers=headers)
            ).status == 403
        clipboard.get_text.assert_not_awaited()
        clipboard.set_text.assert_not_awaited()
        headers = {bridge.TOKEN_HEADER: token}
        response = await client.get("/clipboard", headers=headers)
        assert response.status == 200
        assert (await response.json())["text"] == "secret text"
        assert (
            await client.post("/clipboard", json={"text": "ok"}, headers=headers)
        ).status == 200
        clipboard.set_text.assert_awaited_once_with("ok")
        # The token does not widen the lock rule: a locked desktop is still refused.
        clipboard.get_text.side_effect = mod.DesktopLockedError()
        assert (await client.get("/clipboard", headers=headers)).status == 423


@pytest.mark.asyncio
async def test_backend_reports_lock_without_returning_clipboard(tmp_path: Path) -> None:
    mod = clip_module()
    bridge = load("clipboard_bridge", "scripts/chatgpt-native/bridge.py")
    clipboard = AsyncMock()
    clipboard.get_text.side_effect = mod.DesktopLockedError()
    async with TestClient(
        TestServer(clipboard_app(bridge, tmp_path, {"127.0.0.1"}, clipboard))
    ) as client:
        response = await client.get("/clipboard")
        assert response.status == 423
        assert "text" not in await response.json()


@pytest.mark.asyncio
async def test_expired_queued_write_never_changes_the_clipboard() -> None:
    mod = clip_module()
    clipboard = mod.DesktopClipboard(Path("/missing/xclip"))
    clipboard.operation_timeout = 0.05
    clipboard.locked = AsyncMock(return_value=False)
    clipboard._write = AsyncMock()
    async with clipboard._mutex:
        pending = asyncio.create_task(clipboard.set_text("must expire in the queue"))
        await asyncio.sleep(0.08)
    with pytest.raises(TimeoutError):
        await pending
    clipboard._write.assert_not_awaited()


@pytest.mark.asyncio
async def test_lock_during_write_revokes_the_owned_selection() -> None:
    mod = clip_module()
    clipboard = mod.DesktopClipboard(Path("/missing/xclip"))
    clipboard.locked = AsyncMock(side_effect=[False, True])

    async def acquire(_text: str) -> None:
        clipboard._owner = object()

    clipboard._write = AsyncMock(side_effect=acquire)
    clipboard.close = AsyncMock()
    with pytest.raises(mod.DesktopLockedError):
        await clipboard.set_text("in-flight text")
    clipboard.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_write_failure_before_acquiring_clipboard_preserves_previous_owner() -> (
    None
):
    mod = clip_module()
    clipboard = mod.DesktopClipboard(Path("/missing/xclip"))
    previous = object()
    clipboard._owner = previous
    clipboard.locked = AsyncMock(return_value=False)
    clipboard._write = AsyncMock(side_effect=RuntimeError("Display unavailable"))
    clipboard.close = AsyncMock()
    with pytest.raises(RuntimeError, match="Display unavailable"):
        await clipboard.set_text("not delivered")
    assert clipboard._owner is previous
    clipboard.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_errors_before_xclip_owns_the_selection_are_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = clip_module()
    clipboard = mod.DesktopClipboard(Path("/missing/xclip"))
    clipboard._environment = AsyncMock(return_value={})
    clipboard.locked = AsyncMock(return_value=False)
    clipboard._read = AsyncMock(
        side_effect=[RuntimeError("image only"), ValueError("old text"), "новый"]
    )
    writer = MagicMock(returncode=None)
    writer.stdin.drain = AsyncMock()
    writer.stdin.wait_closed = AsyncMock()
    writer.wait = AsyncMock()
    monkeypatch.setattr(
        mod.asyncio, "create_subprocess_exec", AsyncMock(return_value=writer)
    )
    await clipboard.set_text("новый")
    assert clipboard._owner is writer
    assert clipboard._read.await_count == 3
    writer.kill.assert_not_called()


@pytest.mark.asyncio
async def test_other_permission_errors_are_not_reported_as_a_locked_desktop(
    tmp_path: Path,
) -> None:
    mod = clip_module()
    bridge = load("clipboard_bridge", "scripts/chatgpt-native/bridge.py")
    clipboard = AsyncMock()
    clipboard.get_text.side_effect = PermissionError("xclip is not executable")
    app = clipboard_app(bridge, tmp_path, {"127.0.0.1"}, clipboard)
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/clipboard")
        assert response.status == 503
        assert (await response.json())["error"] == "clipboard_unavailable"
        clipboard.get_text.side_effect = mod.DesktopLockedError()
        assert (await client.get("/clipboard")).status == 423
