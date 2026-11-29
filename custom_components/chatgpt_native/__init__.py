"""Expose the host's separate native GUI through existing HA administrator auth."""

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol
from aiohttp import ClientError, ClientTimeout, WSMsgType, web
from homeassistant.auth.models import User
from homeassistant.components import panel_custom
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

_LOGGER = logging.getLogger(__name__)

BASE = "/api/chatgpt_native"
DEFAULT_BACKEND = "http://127.0.0.1:6081"
TOKEN_HEADER = "X-ChatGPT-Native-Token"  # noqa: S105 - header name, not a secret
# Optional per-host override beside secrets.yaml (gitignored). A shared package
# cannot name a secret that one host lacks: a missing !secret stops HA's whole
# configuration load, while a missing file simply keeps the safe default below.
LOCAL_CONFIG = "chatgpt_native.local.json"
CONFIG_SCHEMA = vol.Schema(
    {
        "chatgpt_native": vol.Schema(
            {
                vol.Optional("backend_url", default=DEFAULT_BACKEND): cv.url,
            }
        ),
    },
    extra=vol.ALLOW_EXTRA,
)
LOCAL_SCHEMA = vol.Schema(
    {
        vol.Optional("backend_url"): cv.url,
        vol.Optional("backend_token"): vol.Match(r"^[A-Za-z0-9_-]{16,}\Z"),
    }
)
COOKIE = "ha_ingress_session"
MAX_BODY_BYTES = 400000
MAX_TEXT_BYTES = 65536


def load_local_override(path: Path) -> dict[str, str]:
    """Read the host-local backend override; absent or invalid keeps the default."""
    try:
        return LOCAL_SCHEMA(json.loads(path.read_text()))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, vol.Invalid) as exc:
        _LOGGER.warning("Ignoring unusable %s: %s", path.name, exc)
        return {}


async def require_admin(hass: HomeAssistant, session: str) -> User:
    """Resolve an existing Ingress session and recheck current HA permissions."""
    store = hass.data.get("ingress", {}).get("config")
    info = store.check_user_token(session) if store else None
    if not info:
        raise web.HTTPUnauthorized
    user = await hass.auth.async_get_user(info["id"])
    if not user or not user.is_active or not user.is_admin:
        raise web.HTTPForbidden
    return user


class SessionView(HomeAssistantView):
    """Issue an HttpOnly cookie using an already authenticated HA session."""

    url = BASE + "/session"
    name = "api:chatgpt_native:session"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        """Store the HA instance."""
        self.hass = hass

    async def post(self, request: web.Request) -> web.Response:
        """Bind the existing Ingress session to the authenticated administrator."""
        data = await request.json()
        session = data.get("session", "")
        user = await require_admin(self.hass, session)
        if user.id != request["hass_user"].id:
            raise web.HTTPForbidden
        response = web.json_response({"ready": True})
        response.set_cookie(
            COOKIE,
            session,
            path=BASE,
            httponly=True,
            secure=request.secure,
            samesite="Strict",
            max_age=300,
        )
        return response


class ClipboardView(HomeAssistantView):
    """Text clipboard commands require a currently active HA administrator."""

    url = BASE + "/clipboard"
    name = "api:chatgpt_native:clipboard"
    requires_auth = True

    def __init__(
        self, hass: HomeAssistant, backend: str, token: str | None = None
    ) -> None:
        """Store the HTTP client, backend URL and optional backend token."""
        self.client = async_get_clientsession(hass)
        self.backend = backend.rstrip("/")
        self.headers = {TOKEN_HEADER: token} if token else {}

    @staticmethod
    def authorize(request: web.Request) -> None:
        """Require a currently active administrator."""
        user = request.get("hass_user")
        if user is None:
            raise web.HTTPUnauthorized
        if not user.is_active or not user.is_admin:
            raise web.HTTPForbidden

    async def _proxy(self, method: str, data: Any = None) -> web.Response:
        try:
            async with self.client.request(
                method,
                self.backend + "/clipboard",
                json=data,
                headers=self.headers,
                timeout=ClientTimeout(total=12),
                allow_redirects=False,
            ) as response:
                if response.status in {401, 403}:
                    # The bridge refused our token: a configuration error, not content.
                    _LOGGER.warning(
                        "ChatGPT Native clipboard bridge refused the request (HTTP %s)",
                        response.status,
                    )
                    raise web.HTTPServiceUnavailable
                body = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    body.extend(chunk)
                    if len(body) > MAX_BODY_BYTES:
                        raise web.HTTPBadGateway
                return web.Response(
                    body=body,
                    status=response.status,
                    headers={
                        "Content-Type": "application/json",
                        "Cache-Control": "no-store",
                    },
                )
        except (ClientError, TimeoutError):
            raise web.HTTPServiceUnavailable from None

    async def get(self, request: web.Request) -> web.Response:
        """Return the desktop clipboard text."""
        self.authorize(request)
        return await self._proxy("GET")

    async def post(self, request: web.Request) -> web.Response:
        """Set the desktop clipboard text."""
        self.authorize(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType
        body = bytearray()
        async for chunk in request.content.iter_chunked(8192):
            body.extend(chunk)
            if len(body) > MAX_BODY_BYTES:
                raise web.HTTPRequestEntityTooLarge(
                    max_size=MAX_BODY_BYTES, actual_size=len(body)
                )
        try:
            payload = json.loads(body)
            text = payload.get("text") if isinstance(payload, dict) else None
            if (
                not isinstance(text, str)
                or "\0" in text
                or len(text.encode("utf-8")) > MAX_TEXT_BYTES
            ):
                raise ValueError  # noqa: TRY301 - handled by the except below
        except (ValueError, UnicodeError, RecursionError):
            raise web.HTTPBadRequest from None
        return await self._proxy("POST", {"text": text})


class GUIView(HomeAssistantView):
    """Proxy GUI assets and VNC WebSocket for current administrators."""

    url = BASE + "/{path:.*}"
    name = "api:chatgpt_native:gui"
    requires_auth = False

    def __init__(
        self,
        hass: HomeAssistant,
        backend: str = DEFAULT_BACKEND,
        token: str | None = None,
    ) -> None:
        """Store the HA instance, backend address and optional backend token."""
        self.hass = hass
        self.client = async_get_clientsession(hass)
        self.backend = backend.rstrip("/")
        self.headers = {TOKEN_HEADER: token} if token else {}
        self.backend_failing = False

    def unavailable(self, exc: Exception) -> web.HTTPServiceUnavailable:
        """Report a backend failure once per outage (a wrong token shows here too)."""
        if not self.backend_failing:
            _LOGGER.warning("ChatGPT Native desktop backend unavailable: %s", exc)
            self.backend_failing = True
        return web.HTTPServiceUnavailable(text="Desktop is unavailable")

    async def get(self, request: web.Request, path: str) -> web.StreamResponse:
        """Authorize before serving any asset or upgrading a WebSocket."""
        session = request.cookies.get(COOKIE, "")
        await require_admin(self.hass, session)
        # Relative assets only; the backend address comes from admin-owned config.
        if path.startswith("/") or ".." in path.split("/"):
            raise web.HTTPBadRequest
        url = self.backend + "/" + path
        if path == "websockify":
            ws = web.WebSocketResponse(protocols=["binary"])
            try:
                upstream = await self.client.ws_connect(
                    url, protocols=["binary"], headers=self.headers
                )
            except (ClientError, TimeoutError) as exc:
                # A stopped desktop is an expected state; the panel retries.
                raise self.unavailable(exc) from exc
            self.backend_failing = False
            async with upstream:
                await ws.prepare(request)

                async def relay(source: Any, target: Any) -> None:
                    async for message in source:
                        if message.type == WSMsgType.BINARY:
                            await target.send_bytes(message.data)
                        elif message.type == WSMsgType.TEXT:
                            await target.send_str(message.data)

                async def recheck() -> None:
                    while True:
                        await asyncio.sleep(30)
                        await require_admin(self.hass, session)

                tasks = [
                    asyncio.create_task(relay(ws, upstream)),
                    asyncio.create_task(relay(upstream, ws)),
                    asyncio.create_task(recheck()),
                ]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await ws.close()
            return ws
        try:
            async with self.client.get(
                url, params=request.query, headers=self.headers, allow_redirects=False
            ) as upstream:
                body = await upstream.read()
                if upstream.status in {401, 403}:
                    # The bridge refused our token: a configuration error, not content.
                    msg = f"bridge refused the request (HTTP {upstream.status})"
                    raise self.unavailable(RuntimeError(msg))
                self.backend_failing = False
                return web.Response(
                    body=body,
                    status=upstream.status,
                    headers={
                        "Content-Type": upstream.headers.get(
                            "Content-Type", "application/octet-stream"
                        ),
                        "Cache-Control": "no-store",
                    },
                )
        except (ClientError, TimeoutError) as exc:
            raise self.unavailable(exc) from exc


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the protected proxy and administrator sidebar panel."""
    settings = {
        **config["chatgpt_native"],
        **await hass.async_add_executor_job(
            load_local_override, Path(hass.config.path(LOCAL_CONFIG))
        ),
    }
    hass.http.register_view(SessionView(hass))
    hass.http.register_view(
        ClipboardView(hass, settings["backend_url"], settings.get("backend_token"))
    )
    hass.http.register_view(
        GUIView(hass, settings["backend_url"], settings.get("backend_token"))
    )
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                "/chatgpt-native-panel.js",
                str(Path(__file__).with_name("panel.js")),
                cache_headers=False,
            )
        ]
    )
    await panel_custom.async_register_panel(
        hass,
        webcomponent_name="chatgpt-native-panel",
        frontend_url_path="chatgpt-native",
        sidebar_title="ChatGPT Native",
        sidebar_icon="mdi:desktop-mac",
        module_url="/chatgpt-native-panel.js",
        require_admin=True,
    )
    await panel_custom.async_register_panel(
        hass,
        webcomponent_name="ubuntu-desktop-panel",
        frontend_url_path="ubuntu-desktop",
        sidebar_title="Ubuntu Desktop",
        sidebar_icon="mdi:monitor",
        module_url="/chatgpt-native-panel.js",
        require_admin=True,
    )
    return True
