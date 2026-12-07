"""Clipboard access must retain HA administrator authorization on every call."""

import json
import secrets
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web

from custom_components import chatgpt_native as native


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user",
    [
        None,
        SimpleNamespace(is_admin=False, is_active=True),
        SimpleNamespace(is_admin=True, is_active=False),
    ],
)
async def test_clipboard_refuses_non_administrators_before_proxying(
    user: SimpleNamespace | None,
) -> None:
    assert hasattr(native, "ClipboardView"), (
        "An authenticated clipboard route is required"
    )
    view = native.ClipboardView.__new__(native.ClipboardView)
    view._proxy = AsyncMock()
    for method in (view.get, view.post):
        with pytest.raises((web.HTTPUnauthorized, web.HTTPForbidden)):
            await method({"hass_user": user})
    view._proxy.assert_not_awaited()


@pytest.mark.asyncio
async def test_clipboard_get_is_authenticated_and_not_public() -> None:
    assert hasattr(native, "ClipboardView"), (
        "An authenticated clipboard route is required"
    )
    assert native.ClipboardView.requires_auth
    view = native.ClipboardView.__new__(native.ClipboardView)
    view._proxy = AsyncMock(return_value="OK")
    assert (
        await view.get({"hass_user": SimpleNamespace(is_admin=True, is_active=True)})
        == "OK"
    )
    view._proxy.assert_awaited_once()


ADMIN = SimpleNamespace(is_admin=True, is_active=True)
BACKEND = "http://192.0.2.10:6081"


class FakeRequest(dict):
    """A request carrying the HA user and a small JSON body."""

    content_type = "application/json"

    def __init__(self, user: SimpleNamespace | None, body: bytes = b"") -> None:
        super().__init__(hass_user=user)

        async def chunks(_size: int) -> AsyncIterator[bytes]:
            yield body

        self.content = SimpleNamespace(iter_chunked=chunks)


def bridge_reply(status: int = 200, body: bytes = b'{"text": "desktop"}') -> MagicMock:
    async def chunks(_size: int) -> AsyncIterator[bytes]:
        yield body

    upstream = MagicMock(status=status)
    upstream.content.iter_chunked = chunks
    context = MagicMock()
    context.__aenter__.return_value = upstream
    return context


def clipboard_view(
    monkeypatch: pytest.MonkeyPatch, client: MagicMock, token: str | None
) -> native.ClipboardView:
    monkeypatch.setattr(native, "async_get_clientsession", lambda _hass: client)
    return native.ClipboardView(SimpleNamespace(), BACKEND + "/", token)


@pytest.mark.asyncio
async def test_clipboard_requests_carry_the_bridge_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = secrets.token_urlsafe(24)
    client = MagicMock()
    client.request.return_value = bridge_reply()
    view = clipboard_view(monkeypatch, client, token)
    assert (await view.get(FakeRequest(ADMIN))).status == 200
    assert (await view.post(FakeRequest(ADMIN, b'{"text": "hi"}'))).status == 200
    get_call, post_call = client.request.call_args_list
    assert get_call.args == ("GET", BACKEND + "/clipboard")
    assert post_call.args == ("POST", BACKEND + "/clipboard")
    assert post_call.kwargs["json"] == {"text": "hi"}
    for call in (get_call, post_call):
        assert call.kwargs["headers"] == {native.TOKEN_HEADER: token}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_bridge_refusing_the_token_is_a_503_not_a_clipboard_reply(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    client = MagicMock()
    client.request.return_value = bridge_reply(status, b'{"error": "forbidden"}')
    view = clipboard_view(monkeypatch, client, secrets.token_urlsafe(24))
    with pytest.raises(web.HTTPServiceUnavailable):
        await view.get(FakeRequest(ADMIN))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "content_type", "refusal"),
    [
        (b'{"text": "x"}', "text/plain", web.HTTPUnsupportedMediaType),
        (b"{", "application/json", web.HTTPBadRequest),
        (b"\xff", "application/json", web.HTTPBadRequest),
        (b'{"text": 5}', "application/json", web.HTTPBadRequest),
        (b'{"text": "a\\u0000b"}', "application/json", web.HTTPBadRequest),
        (
            json.dumps({"text": "я" * 40000}).encode(),
            "application/json",
            web.HTTPBadRequest,
        ),
        (b"[" * 100000, "application/json", web.HTTPBadRequest),
        (b" " * 400001, "application/json", web.HTTPRequestEntityTooLarge),
    ],
)
async def test_invalid_clipboard_writes_are_refused_before_the_bridge(
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    content_type: str,
    refusal: type[web.HTTPException],
) -> None:
    client = MagicMock()
    view = clipboard_view(monkeypatch, client, secrets.token_urlsafe(24))
    request = FakeRequest(ADMIN, body)
    request.content_type = content_type
    with pytest.raises(refusal):
        await view.post(request)
    client.request.assert_not_called()


@pytest.mark.asyncio
async def test_non_administrator_never_reaches_the_bridge_even_with_a_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MagicMock()
    view = clipboard_view(monkeypatch, client, secrets.token_urlsafe(24))
    non_admin = SimpleNamespace(is_admin=False, is_active=True)
    with pytest.raises(web.HTTPForbidden):
        await view.get(FakeRequest(non_admin))
    with pytest.raises(web.HTTPForbidden):
        await view.post(FakeRequest(non_admin, b'{"text": "x"}'))
    client.request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_file", [True, False])
async def test_setup_gives_the_clipboard_route_the_local_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, with_file: bool
) -> None:
    async def run(func: Callable, *args: object) -> object:
        return func(*args)

    hass = SimpleNamespace(
        async_add_executor_job=run,
        config=SimpleNamespace(path=lambda name: str(tmp_path / name)),
        http=SimpleNamespace(
            register_view=MagicMock(), async_register_static_paths=AsyncMock()
        ),
    )
    monkeypatch.setattr(native, "async_get_clientsession", lambda _hass: MagicMock())
    monkeypatch.setattr(native.panel_custom, "async_register_panel", AsyncMock())
    token = secrets.token_urlsafe(24)
    if with_file:
        (tmp_path / native.LOCAL_CONFIG).write_text(
            json.dumps({"backend_url": BACKEND, "backend_token": token})
        )
    assert await native.async_setup(hass, native.CONFIG_SCHEMA({"chatgpt_native": {}}))
    view = next(
        call.args[0]
        for call in hass.http.register_view.call_args_list
        if isinstance(call.args[0], native.ClipboardView)
    )
    if with_file:
        assert view.backend == BACKEND
        assert view.headers == {native.TOKEN_HEADER: token}
    else:
        assert view.backend == native.DEFAULT_BACKEND
        assert view.headers == {}
