"""Regression tests for the physical-desktop bridge transport."""

import asyncio
import importlib.util
import os
import secrets
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[2]


def module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "desktop_bridge", ROOT / "scripts/chatgpt-native/bridge.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.asyncio
async def test_private_unix_socket_passes_rfb_and_input(tmp_path) -> None:
    sock = tmp_path / "vnc.sock"
    echoed = asyncio.Future()

    async def rfb(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"RFB 003.008\n")
        await writer.drain()
        echoed.set_result(await reader.readexactly(12))
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(rfb, path=sock)
    try:
        async with (
            TestClient(
                TestServer(
                    module().create_app(tmp_path, {"127.0.0.1"}, vnc_socket=str(sock))
                )
            ) as client,
            client.ws_connect("/websockify", protocols=["binary"]) as ws,
        ):
            msg = await ws.receive(timeout=3)
            assert msg.data == b"RFB 003.008\n"
            await ws.send_bytes(msg.data)
            assert await asyncio.wait_for(echoed, 3) == msg.data
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_absent_socket_returns_service_unavailable_not_a_fake_desktop(
    tmp_path,
) -> None:
    async with TestClient(
        TestServer(
            module().create_app(
                tmp_path, {"127.0.0.1"}, vnc_socket=str(tmp_path / "missing.sock")
            )
        )
    ) as client:
        assert (await client.get("/health")).status == 503
        assert (await client.get("/websockify")).status == 503


@pytest.mark.asyncio
async def test_physical_desktop_does_not_trust_forwarded_peer(tmp_path) -> None:
    async with TestClient(
        TestServer(
            module().create_app(
                tmp_path, {"192.0.2.20"}, vnc_socket=str(tmp_path / "missing.sock")
            )
        )
    ) as client:
        response = await client.get(
            "/health", headers={"X-Forwarded-For": "192.0.2.20"}
        )
        assert response.status == 403


TOKEN = secrets.token_urlsafe(24)


def guarded_app(tmp_path: Path, vnc_socket: Path) -> web.Application:
    (tmp_path / "vnc.html").write_text("desktop")
    return module().create_app(
        tmp_path, {"127.0.0.1"}, vnc_socket=str(vnc_socket), token=TOKEN
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/vnc.html", "/health", "/websockify"])
@pytest.mark.parametrize("headers", [{}, {"X-ChatGPT-Native-Token": "wrong"}])
async def test_allowed_peer_without_the_token_is_forbidden(
    tmp_path, path: str, headers: dict[str, str]
) -> None:
    async with TestClient(TestServer(guarded_app(tmp_path, tmp_path / "x"))) as client:
        assert (await client.get(path, headers=headers)).status == 403


@pytest.mark.asyncio
async def test_token_opens_assets_and_the_rfb_relay(tmp_path) -> None:
    sock = tmp_path / "vnc.sock"

    async def rfb(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"RFB 003.008\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(rfb, path=sock)
    headers = {"X-ChatGPT-Native-Token": TOKEN}
    try:
        async with TestClient(TestServer(guarded_app(tmp_path, sock))) as client:
            assert (await client.get("/vnc.html", headers=headers)).status == 200
            async with client.ws_connect(
                "/websockify", protocols=["binary"], headers=headers
            ) as ws:
                assert (await ws.receive(timeout=3)).data == b"RFB 003.008\n"
    finally:
        server.close()
        await server.wait_closed()


def test_empty_token_is_not_a_credential(tmp_path) -> None:
    with pytest.raises(ValueError, match="token"):
        module().create_app(tmp_path, {"127.0.0.1"}, token="")


@pytest.mark.asyncio
async def test_plain_get_to_websockify_is_a_bad_request_not_a_server_error(
    tmp_path,
) -> None:
    sock = tmp_path / "vnc.sock"

    async def rfb(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"RFB 003.008\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(rfb, path=sock)
    try:
        async with TestClient(
            TestServer(
                module().create_app(tmp_path, {"127.0.0.1"}, vnc_socket=str(sock))
            )
        ) as client:
            assert (await client.get("/websockify")).status == 400
    finally:
        server.close()
        await server.wait_closed()


def test_bridge_refuses_to_listen_off_loopback_without_a_token() -> None:
    env = {k: v for k, v in os.environ.items() if k != "CHATGPT_NATIVE_TOKEN_FILE"}
    result = subprocess.run(  # noqa: S603 - fixed argv, test-controlled env
        [sys.executable, str(ROOT / "scripts/chatgpt-native/bridge.py")],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
        env={**env, "CHATGPT_NATIVE_LISTEN_HOST": "192.0.2.1"},
    )
    assert result.returncode != 0
    assert "CHATGPT_NATIVE_TOKEN_FILE" in result.stderr


def test_non_utf8_token_header_is_refused_not_an_error() -> None:
    request = SimpleNamespace(
        remote="127.0.0.1", headers={"X-ChatGPT-Native-Token": "\udcff" * 20}
    )
    assert module().permitted(request, {"127.0.0.1"}, TOKEN) is False
