"""Authorization regressions with no real account or credential changes."""

import importlib.util
import json
import secrets
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import homeassistant  # noqa: F401 - installs HA's validation library before the component imports it
import pytest
import yaml
from aiohttp import ClientConnectionError, web

spec = importlib.util.spec_from_file_location(
    "native", Path(__file__).parents[2] / "custom_components/chatgpt_native/__init__.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def make_hass() -> tuple[SimpleNamespace, str, SimpleNamespace]:
    """Build an isolated session store and current-user resolver."""
    session = uuid4().hex
    admin = SimpleNamespace(id="a", is_active=True, is_admin=True)
    store = SimpleNamespace(
        check_user_token=lambda value: {"id": "a"} if value == session else None
    )
    auth = SimpleNamespace(async_get_user=AsyncMock(return_value=admin))
    hass = SimpleNamespace(data={"ingress": {"config": store}}, auth=auth)
    return hass, session, admin


@pytest.mark.asyncio
async def test_current_administrator_is_allowed() -> None:
    hass, session, admin = make_hass()
    if await module.require_admin(hass, session) is not admin:
        pytest.fail("The current administrator was not resolved")


@pytest.mark.asyncio
@pytest.mark.parametrize("session", ["", "expired"])
async def test_missing_or_expired_session_is_unauthorized(session: str) -> None:
    hass, _, _ = make_hass()
    with pytest.raises(web.HTTPUnauthorized):
        await module.require_admin(hass, session)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user",
    [
        None,
        SimpleNamespace(is_active=False, is_admin=True),
        SimpleNamespace(is_active=True, is_admin=False),
    ],
)
async def test_deleted_inactive_or_non_admin_user_is_forbidden(
    user: SimpleNamespace | None,
) -> None:
    hass, session, _ = make_hass()
    hass.auth.async_get_user.return_value = user
    with pytest.raises(web.HTTPForbidden):
        await module.require_admin(hass, session)


@pytest.mark.asyncio
async def test_role_revocation_invalidates_existing_session() -> None:
    hass, session, admin = make_hass()
    await module.require_admin(hass, session)
    admin.is_admin = False
    with pytest.raises(web.HTTPForbidden):
        await module.require_admin(hass, session)


def test_empty_yaml_configuration_is_accepted() -> None:
    config = {"chatgpt_native": {}}
    if (
        module.CONFIG_SCHEMA(config)["chatgpt_native"]["backend_url"]
        != module.DEFAULT_BACKEND
    ):
        pytest.fail("The existing empty YAML configuration was changed")


def test_shared_package_names_no_secret_that_a_host_may_lack() -> None:
    package = (Path(__file__).parents[2] / "packages/chatgpt_native.yaml").read_text()
    assert "!secret" not in package
    assert yaml.safe_load(package) == {"chatgpt_native": {}}


def test_local_override_is_optional_and_validated(tmp_path: Path) -> None:
    path = tmp_path / module.LOCAL_CONFIG
    assert module.load_local_override(path) == {}
    token = secrets.token_urlsafe(24)
    path.write_text(
        json.dumps({"backend_url": "http://192.0.2.10:6081", "backend_token": token})
    )
    assert module.load_local_override(path) == {
        "backend_url": "http://192.0.2.10:6081",
        "backend_token": token,
    }
    for unusable in (
        "{",
        '{"backend_url": "not a url"}',
        '{"extra": 1}',
        '{"backend_token": "abcdefghijklmnop\\n"}',
        '{"backend_token": "short"}',
    ):
        path.write_text(unusable)
        assert module.load_local_override(path) == {}


def upstream_response() -> MagicMock:
    upstream = MagicMock(status=200, headers={"Content-Type": "text/plain"})
    upstream.read = AsyncMock(return_value=b"desktop")
    context = MagicMock()
    context.__aenter__.return_value = upstream
    return context


def make_view(
    monkeypatch: pytest.MonkeyPatch, client: MagicMock, token: str | None = None
) -> tuple:
    hass, session, _ = make_hass()
    monkeypatch.setattr(module, "async_get_clientsession", lambda _hass: client)
    request = SimpleNamespace(cookies={module.COOKIE: session}, query={})
    return module.GUIView(hass, "http://192.0.2.10:6081/", token), request


@pytest.mark.asyncio
async def test_backend_token_is_sent_with_every_upstream_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MagicMock()
    client.get.return_value = upstream_response()
    token = secrets.token_urlsafe(24)
    view, request = make_view(monkeypatch, client, token)
    response = await view.get(request, "vnc.html")
    assert response.body == b"desktop"
    assert client.get.call_args.args == ("http://192.0.2.10:6081/vnc.html",)
    assert client.get.call_args.kwargs["headers"] == {module.TOKEN_HEADER: token}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["websockify", "vnc.html"])
async def test_unreachable_desktop_is_503_not_an_error_traceback(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    client = MagicMock()
    client.ws_connect = AsyncMock(side_effect=ClientConnectionError)
    client.get.side_effect = ClientConnectionError
    view, request = make_view(monkeypatch, client)
    with pytest.raises(web.HTTPServiceUnavailable):
        await view.get(request, path)


@pytest.mark.asyncio
async def test_backend_token_is_sent_on_the_websocket_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MagicMock()
    client.ws_connect = AsyncMock(side_effect=ClientConnectionError)
    token = secrets.token_urlsafe(24)
    view, request = make_view(monkeypatch, client, token)
    with pytest.raises(web.HTTPServiceUnavailable):
        await view.get(request, "websockify")
    assert client.ws_connect.call_args.kwargs["headers"] == {module.TOKEN_HEADER: token}


@pytest.mark.asyncio
@pytest.mark.parametrize("with_file", [True, False])
async def test_local_file_overrides_yaml_and_its_absence_keeps_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, with_file: bool
) -> None:
    hass, _, _ = make_hass()

    async def run(func: Callable, *args: object) -> object:
        return func(*args)

    hass.async_add_executor_job = run
    hass.config = SimpleNamespace(path=lambda name: str(tmp_path / name))
    hass.http = SimpleNamespace(
        register_view=MagicMock(), async_register_static_paths=AsyncMock()
    )
    monkeypatch.setattr(module, "async_get_clientsession", lambda _hass: MagicMock())
    monkeypatch.setattr(module.panel_custom, "async_register_panel", AsyncMock())
    token = secrets.token_urlsafe(24)
    if with_file:
        (tmp_path / module.LOCAL_CONFIG).write_text(
            json.dumps(
                {"backend_url": "http://192.0.2.10:6081", "backend_token": token}
            )
        )
    config = module.CONFIG_SCHEMA({"chatgpt_native": {}})
    assert await module.async_setup(hass, config)
    view = next(
        call.args[0]
        for call in hass.http.register_view.call_args_list
        if isinstance(call.args[0], module.GUIView)
    )
    if with_file:
        assert view.backend == "http://192.0.2.10:6081"
        assert view.headers == {module.TOKEN_HEADER: token}
    else:
        assert view.backend == module.DEFAULT_BACKEND
        assert view.headers == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_bridge_refusing_the_token_is_a_503_and_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    client = MagicMock()
    context = upstream_response()
    context.__aenter__.return_value.status = status
    client.get.return_value = context
    view, request = make_view(monkeypatch, client, secrets.token_urlsafe(24))
    for _ in range(2):
        with pytest.raises(web.HTTPServiceUnavailable):
            await view.get(request, "vnc.html")
    assert sum("bridge refused" in r.getMessage() for r in caplog.records) == 1
