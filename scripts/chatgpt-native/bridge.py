# ruff: noqa: INP001 - Standalone service in a non-importable hyphenated directory.
"""Private noVNC bridge. HA performs user authentication before proxying here."""

import asyncio
import contextlib
import hmac
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

ROOT = Path.home() / ".local/share/chatgpt-native-ha/gui-runtime/root/usr/share/novnc"
MAX_PORT = 65535
MAX_TEXT_BYTES = 65536
MAX_BODY_BYTES = 400000
TOKEN_HEADER = "X-ChatGPT-Native-Token"  # noqa: S105 - header name, not a secret
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def permitted(request: web.Request, allowed_peers: set[str], token: str | None) -> bool:
    """Check the transport peer and, when configured, the shared token."""
    if request.remote not in allowed_peers:
        return False
    # aiohttp decodes header bytes with surrogateescape; encode them back losslessly.
    presented = request.headers.get(TOKEN_HEADER, "").encode("utf-8", "surrogateescape")
    return token is None or hmac.compare_digest(presented, token.encode())


def add_clipboard_routes(
    app: web.Application, clipboard: Any, locked_error: type[Exception]
) -> None:
    """
    Serve the text clipboard through the app's existing request guard.

    The routes join the application that already carries the peer and token
    middleware, so they are refused exactly like every other route.
    The locked-desktop error is passed in so that other permission failures
    (such as a non-executable xclip) are reported as an unavailable clipboard,
    not as a locked desktop.
    """

    async def clipboard_request(request: web.Request) -> web.Response:
        try:
            if request.method == "POST":
                if request.content_type != "application/json":
                    raise web.HTTPUnsupportedMediaType
                payload = await request.json()
                text = payload.get("text") if isinstance(payload, dict) else None
                if (
                    not isinstance(text, str)
                    or "\0" in text
                    or len(text.encode("utf-8")) > MAX_TEXT_BYTES
                ):
                    msg = "Plain text up to 64 KiB is required"
                    raise ValueError(msg)  # noqa: TRY301 - handled by the except below
                await clipboard.set_text(text)
                result = {"ready": True}
            else:
                result = {"text": await clipboard.get_text()}
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        except locked_error:
            return web.json_response(
                {"error": "desktop_locked"},
                status=423,
                headers={"Cache-Control": "no-store"},
            )
        except (ValueError, UnicodeError):
            return web.json_response({"error": "invalid_text"}, status=400)
        except (OSError, RuntimeError, TimeoutError):
            return web.json_response({"error": "clipboard_unavailable"}, status=503)

    async def cleanup(_app: web.Application) -> None:
        await clipboard.close()

    app.router.add_get("/clipboard", clipboard_request)
    app.router.add_post("/clipboard", clipboard_request)
    app.on_cleanup.append(cleanup)


def create_app(
    root: Path,
    allowed_peers: set[str],
    vnc_port: int = 5901,
    *,
    vnc_socket: str | None = None,
    token: str | None = None,
) -> web.Application:
    """
    Serve only allowed source addresses that also present the shared token.

    The address alone is not authentication: every container on the HA host shares it.
    Forwarded headers are never trusted. A token, when given, guards every route.
    """
    if not allowed_peers or not 1 <= vnc_port <= MAX_PORT or token == "":
        msg = "A peer allowlist, a valid VNC port and a non-empty token are required"
        raise ValueError(msg)

    @web.middleware
    async def private_peer(
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        if not permitted(request, allowed_peers, token):
            raise web.HTTPForbidden
        return await handler(request)

    async def connect() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if vnc_socket:
            return await asyncio.open_unix_connection(vnc_socket)
        return await asyncio.open_connection("127.0.0.1", vnc_port)

    async def health(_request: web.Request) -> web.Response:
        try:
            reader, writer = await asyncio.wait_for(connect(), 2)
            try:
                banner = await asyncio.wait_for(reader.readexactly(12), 2)
                return web.json_response(
                    {"ready": banner.startswith(b"RFB ")},
                    status=200 if banner.startswith(b"RFB ") else 503,
                )
            finally:
                writer.close()
                await writer.wait_closed()
        except (OSError, TimeoutError, asyncio.IncompleteReadError):
            return web.json_response({"ready": False}, status=503)

    async def websocket(request: web.Request) -> web.WebSocketResponse:
        try:
            reader, writer = await asyncio.wait_for(connect(), 3)
        except (OSError, TimeoutError) as exc:
            raise web.HTTPServiceUnavailable(text="Desktop VNC is not running") from exc
        ws = web.WebSocketResponse(protocols=["binary"], heartbeat=30)
        tasks = []
        try:
            await ws.prepare(request)

            async def incoming() -> None:
                async for message in ws:
                    if message.type == WSMsgType.BINARY:
                        writer.write(message.data)
                        await writer.drain()

            async def outgoing() -> None:
                while data := await reader.read(65536):
                    await ws.send_bytes(data)

            tasks = [asyncio.create_task(incoming()), asyncio.create_task(outgoing())]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            # A plain GET never upgraded: closing it would mask the 400 with a 500.
            if ws.prepared:
                await ws.close()
        return ws

    app = web.Application(middlewares=[private_peer], client_max_size=MAX_BODY_BYTES)
    app.router.add_get("/health", health)
    app.router.add_get("/websockify", websocket)
    app.router.add_static("/", root)
    return app


if __name__ == "__main__":
    peers = {
        p.strip()
        for p in os.environ.get("CHATGPT_NATIVE_ALLOWED_PEERS", "127.0.0.1").split(",")
        if p.strip()
    }
    token_file = os.environ.get("CHATGPT_NATIVE_TOKEN_FILE")
    token = Path(token_file).read_text().strip() if token_file else None
    listen_host = os.environ.get("CHATGPT_NATIVE_LISTEN_HOST", "127.0.0.1")
    if token is None and listen_host not in LOOPBACK_HOSTS:
        # The source address alone is not authentication off the loopback.
        sys.exit("CHATGPT_NATIVE_TOKEN_FILE is required on a non-loopback address")
    app = create_app(
        Path(os.environ.get("CHATGPT_NATIVE_NOVNC_ROOT", str(ROOT))),
        peers,
        int(os.environ.get("CHATGPT_NATIVE_VNC_PORT", "5901")),
        vnc_socket=os.environ.get("CHATGPT_NATIVE_VNC_SOCKET"),
        token=token,
    )
    if executable := os.environ.get("CHATGPT_NATIVE_CLIPBOARD_EXECUTABLE"):
        from text_clipboard import DesktopClipboard, DesktopLockedError

        add_clipboard_routes(
            app, DesktopClipboard(Path(executable)), DesktopLockedError
        )
    web.run_app(
        app,
        host=listen_host,
        port=int(os.environ.get("CHATGPT_NATIVE_LISTEN_PORT", "6081")),
        print=None,
    )
