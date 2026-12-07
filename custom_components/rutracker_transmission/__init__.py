"""RuTracker.org search, login, and Transmission add services."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import suppress
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import (
    parse_qs,
    quote_from_bytes,
    unquote,
    urlencode,
    urlparse,
)

import aiohttp
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring as safe_fromstring
from homeassistant.const import CONF_HOST, CONF_PATH, CONF_PORT

# Home Assistant installs its validation compatibility layer before voluptuous loads.
# isort: split
import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import discovery
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.service import async_register_admin_service

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.core import HomeAssistant, ServiceCall
    from homeassistant.helpers.typing import ConfigType

from .auth_state import (
    TrackerAccessError,
    challenge_evidence,
    classify_session,
    search_failure,
)
from .catalog import (
    MIN_QUOTED_VALUE_LENGTH,
    _all_tokens_match,
    _cookie_header_from_flaresolverr,
    _count_cookies,
    _decode_http_body,
    _extract_count,
    _extract_magnet,
    _form_inputs,
    _forum_ids,
    _labels,
    _login_form_action,
    _looks_like_cloudflare_challenge,
    _looks_like_login_page,
    _looks_like_requested_media,
    _origin,
    _parse_cookies_for_flaresolverr,
    _parse_topic_rows,
    _tokens,
    _topic_id_from_text,
    _topic_id_from_url,
)
from .catalog import (
    MIN_SEARCH_TOKEN_LENGTH as MIN_SEARCH_TOKEN_LENGTH,
)
from .catalog import (
    Candidate as Candidate,
)
from .catalog import (
    _extract_forum_id_from_row as _extract_forum_id_from_row,
)
from .catalog import (
    _extract_size as _extract_size,
)
from .catalog import (
    _extract_title_from_row as _extract_title_from_row,
)
from .catalog import (
    _html_attr as _html_attr,
)
from .catalog import (
    _norm as _norm,
)
from .catalog import (
    _strip_tags as _strip_tags,
)
from .const import (
    DEFAULT_COOKIES_FILE,
    DEFAULT_CREDENTIALS_FILE,
    DEFAULT_FEED_URL,
    DEFAULT_FLARESOLVERR_URL,
    DEFAULT_RUTRACKER_URL,
    DEFAULT_TEST_DOWNLOAD_DIR,
    DEFAULT_TRANSMISSION_HOST,
    DEFAULT_TRANSMISSION_PATH,
    DEFAULT_TRANSMISSION_PORT,
    DEFAULT_USER_AGENT,
    DOMAIN,
    FORUM_NAMES,
    SERVICE_ADD,
    SERVICE_LOGIN,
    SERVICE_SEARCH,
    SIGNAL_RESULTS_UPDATED,
    SIGNAL_SELECTION_UPDATED,
)
from .const import (
    MOVIE_FORUMS as MOVIE_FORUMS,
)
from .const import (
    SERIES_FORUMS as SERIES_FORUMS,
)
from .credentials import CredentialStore

_LOGGER = logging.getLogger(__name__)

CONF_COOKIES_FILE = "cookies_file"
CONF_CREDENTIALS_FILE = "credentials_file"
CONF_RUTRACKER_URL = "rutracker_url"
CONF_FLARESOLVERR_URL = "flaresolverr_url"
CONF_FEED_URL = "feed_url"
# This public configuration key names a credential; its value is not a secret.
CONF_HOST_ACTIONS_TOKEN = "host_actions_token"  # noqa: S105
CONF_HOST_LOGIN_URL = "host_login_url"
CONF_TEST_DOWNLOAD_DIR = "test_download_dir"
CONF_USER_AGENT = "user_agent"
CONF_ENV_FILE = "env_file"

VERIFY_NONE = "none"
VERIFY_QUICK = "quick"
VERIFY_TRANSMISSION = "transmission"
TRACKER_ANNOUNCE_TIMEOUT = 4
TRACKER_ANNOUNCE_MAX_TRACKERS = 2
TRANSMISSION_REMOVE_ATTEMPTS = 3
COOKIE_RECORD_FIELD_COUNT = 7
FAILURE_PREVIEW_LIMIT = 3
FALLBACK_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Optional(
                    CONF_FLARESOLVERR_URL, default=DEFAULT_FLARESOLVERR_URL
                ): cv.string,
                vol.Optional(
                    CONF_RUTRACKER_URL, default=DEFAULT_RUTRACKER_URL
                ): cv.string,
                vol.Optional(CONF_FEED_URL, default=DEFAULT_FEED_URL): cv.string,
                vol.Optional(
                    CONF_COOKIES_FILE, default=DEFAULT_COOKIES_FILE
                ): cv.string,
                vol.Optional(
                    CONF_CREDENTIALS_FILE, default=DEFAULT_CREDENTIALS_FILE
                ): cv.string,
                vol.Optional(CONF_USER_AGENT, default=DEFAULT_USER_AGENT): cv.string,
                vol.Optional(CONF_ENV_FILE, default="/config/.env"): cv.string,
                vol.Optional(CONF_HOST_LOGIN_URL, default=""): cv.string,
                vol.Optional(CONF_HOST_ACTIONS_TOKEN, default=""): cv.string,
                vol.Optional(CONF_HOST, default=DEFAULT_TRANSMISSION_HOST): cv.string,
                vol.Optional(CONF_PORT, default=DEFAULT_TRANSMISSION_PORT): cv.port,
                vol.Optional(CONF_PATH, default=DEFAULT_TRANSMISSION_PATH): cv.string,
                vol.Optional(
                    CONF_TEST_DOWNLOAD_DIR, default=DEFAULT_TEST_DOWNLOAD_DIR
                ): cv.string,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)

SEARCH_SCHEMA = vol.Schema(
    {
        vol.Required("query"): cv.string,
        vol.Optional("media_type", default="series"): vol.In(
            ["series", "movies", "both"]
        ),
        vol.Optional("max_results", default=8): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=30)
        ),
        vol.Optional("verify_mode", default=VERIFY_TRANSMISSION): vol.In(
            [VERIFY_NONE, VERIFY_QUICK, VERIFY_TRANSMISSION]
        ),
        vol.Optional("verify_limit", default=5): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=20)
        ),
        vol.Optional("verify_timeout", default=25): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=180)
        ),
        vol.Optional("min_seeders", default=1): vol.All(
            vol.Coerce(int), vol.Range(min=0)
        ),
        vol.Optional("forums"): vol.Any([vol.Coerce(int)], cv.string),
    }
)

ADD_SCHEMA = vol.Schema(
    {
        vol.Optional("result_id"): cv.string,
        vol.Optional("topic_id"): cv.string,
        vol.Optional("magnet"): cv.string,
        vol.Optional("download_dir"): cv.string,
        vol.Optional("labels"): vol.Any([cv.string], cv.string),
        vol.Optional("paused", default=False): cv.boolean,
    }
)

LOGIN_SCHEMA = vol.Schema(
    {
        vol.Optional("username", default=""): cv.string,
        vol.Optional("password", default=""): cv.string,
        vol.Optional("method", default="http"): vol.In(["auto", "http", "browser"]),
    }
)

STATUS_SCHEMA = vol.Schema({vol.Optional("local_only", default=False): cv.boolean})
RESULT_SELECTION_SCHEMA = vol.Schema({vol.Required("result_id"): cv.string})
TORRENT_SCHEMA = vol.Schema(
    {vol.Required("torrent_id"): vol.All(vol.Coerce(int), vol.Range(min=0))}
)


def _validate_file_index_input(value: Any) -> Any:
    """Reject booleans and fractional indices before integer conversion."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float, str))
        or (isinstance(value, float) and not value.is_integer())
    ):
        message = "File indices must be whole numbers"
        raise vol.Invalid(message)
    return value


FILE_SELECTION_SCHEMA = TORRENT_SCHEMA.extend(
    {
        vol.Required("wanted"): [
            vol.All(_validate_file_index_input, vol.Coerce(int), vol.Range(min=0))
        ],
        vol.Optional("start", default=False): cv.boolean,
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up RuTracker.org Transmission services."""
    domain_config = dict(config.get(DOMAIN, {}))
    runtime = hass.data.setdefault(DOMAIN, {})
    runtime.update(
        {
            "config": domain_config,
            "last_response": {
                "query": "",
                "source": "",
                "searched_at": None,
                "status": "idle",
                "message": "",
                "progress_current": 0,
                "progress_total": 0,
                "selected_result_id": "",
                "results": [],
                "notes": [],
            },
            "cache": {},
            "selected_result_id": "",
            "transmission_session_id": "",
        }
    )

    await discovery.async_load_platform(hass, "sensor", DOMAIN, {}, config)
    await discovery.async_load_platform(hass, "select", DOMAIN, {}, config)

    async def handle_search(call: ServiceCall) -> dict[str, Any]:
        response = await _handle_search(hass, call)
        runtime["last_response"] = response
        runtime["cache"] = {item["id"]: item for item in response.get("results", [])}
        runtime["selected_result_id"] = _first_downloadable_id(
            response.get("results", [])
        )
        runtime["last_response"]["selected_result_id"] = runtime["selected_result_id"]
        async_dispatcher_send(hass, SIGNAL_RESULTS_UPDATED)
        async_dispatcher_send(hass, SIGNAL_SELECTION_UPDATED)
        return response

    async def handle_add(call: ServiceCall) -> dict[str, Any]:
        return await _handle_add(hass, call)

    async def handle_login(call: ServiceCall) -> dict[str, Any]:
        result = await _handle_login(hass, call)
        # A rejected login must not probe another route or validate an older cookie.
        status = await _session_status(hass, check_remote=bool(result.get("ok")))
        if not result.get("ok"):
            if not result.get("password_save_ok"):
                message = "Новый пароль не сохранён: " + str(
                    result.get("error") or "ошибка записи."
                )
            else:
                message = "Пароль сохранён. Вход не выполнен: " + str(
                    result.get("error") or "причина неизвестна."
                )
            status.update(
                {
                    "ok": False,
                    "status": result.get("status", "login_failed"),
                    "message": message,
                    "requires_user_verification": bool(
                        result.get("requires_user_verification")
                    ),
                    **{
                        key: result[key]
                        for key in (
                            "http_status",
                            "access_stage",
                            "challenge_evidence",
                            "password_submitted",
                            "checked_at",
                        )
                        if key in result
                    },
                }
            )
        return {
            **status,
            "password_save_ok": bool(result.get("password_save_ok")),
            "login_ok": bool(result.get("ok")),
            "cookies_count": result.get("cookies_count", 0),
            "error": "" if status["ok"] else status["message"],
            "method": result.get("method", call.data.get("method", "auto")),
            "login_message": "Пароль сохранён. Вход подтверждён."
            if result.get("ok") and status["ok"]
            else status["message"],
        }

    async def handle_status(call: ServiceCall) -> dict[str, Any]:
        return await _session_status(
            hass, check_remote=not call.data.get("local_only", False)
        )

    async def handle_save_credentials(call: ServiceCall) -> dict[str, Any]:
        result = await _save_credentials(hass, call)
        status = await _session_status(hass, check_remote=False)
        return {
            **status,
            **result,
            "status": "saved" if result["ok"] else "save_failed",
            "message": result.get("message")
            or result.get("error", "Ошибка сохранения."),
        }

    async def handle_forget_password(_call: ServiceCall) -> dict[str, Any]:
        await hass.async_add_executor_job(_credential_store(domain_config).forget)
        return {
            "ok": True,
            "password_saved": False,
            "message": "Сохранённый пароль удалён. Текущая сессия сохранена.",
        }

    async def handle_files(call: ServiceCall) -> dict[str, Any]:
        return await _handle_files(hass, call)

    async def handle_select_files(call: ServiceCall) -> dict[str, Any]:
        return await _handle_select_files(hass, call)

    async def handle_verify(call: ServiceCall) -> dict[str, Any]:
        return await _handle_verify(hass, call)

    async def handle_results(_call: ServiceCall) -> dict[str, Any]:
        return {
            **runtime["last_response"],
            "selected_result_id": runtime.get("selected_result_id", ""),
        }

    async def handle_select_result(call: ServiceCall) -> dict[str, Any]:
        result_id = call.data["result_id"]
        item = runtime.get("cache", {}).get(result_id)
        if not item or item.get("downloadable") is False:
            return {
                "ok": False,
                "error": "The selected search result is absent or disabled",
            }
        runtime["selected_result_id"] = result_id
        runtime["last_response"]["selected_result_id"] = result_id
        async_dispatcher_send(hass, SIGNAL_RESULTS_UPDATED)
        async_dispatcher_send(hass, SIGNAL_SELECTION_UPDATED)
        return {"ok": True, "selected_result_id": result_id}

    hass.services.async_register(
        DOMAIN,
        SERVICE_SEARCH,
        handle_search,
        schema=SEARCH_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ADD,
        handle_add,
        schema=ADD_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "status",
        handle_status,
        schema=STATUS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "forget_password",
        handle_forget_password,
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "save_credentials",
        handle_save_credentials,
        schema=LOGIN_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    for name, handler, schema in (
        ("results", handle_results, vol.Schema({})),
        ("select_result", handle_select_result, RESULT_SELECTION_SCHEMA),
        ("files", handle_files, TORRENT_SCHEMA),
        ("select_files", handle_select_files, FILE_SELECTION_SCHEMA),
        ("verify", handle_verify, TORRENT_SCHEMA),
    ):
        hass.services.async_register(
            DOMAIN,
            name,
            handler,
            schema=schema,
            supports_response=SupportsResponse.ONLY,
        )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_LOGIN,
        handle_login,
        schema=LOGIN_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def _torrent_files(hass: HomeAssistant, torrent_id: int) -> list[dict[str, Any]]:
    payload = _rpc_payload(
        await _transmission_rpc(
            hass,
            async_get_clientsession(hass),
            "torrent_get",
            {"ids": [torrent_id], "fields": ["id", "files", "fileStats"]},
        )
    )
    rows = payload.get("torrents", [])
    if len(rows) != 1:
        message = f"Torrent {torrent_id} not found"
        raise ValueError(message)
    files = rows[0].get("files", [])
    stats = rows[0].get("fileStats", rows[0].get("file_stats", []))
    if len(files) != len(stats):
        message = "Inconsistent torrent file metadata"
        raise ValueError(message)
    return [
        {**item, **info, "index": index}
        for index, (item, info) in enumerate(zip(files, stats, strict=False))
    ]


async def _handle_files(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    torrent_id = call.data["torrent_id"]
    try:
        return {
            "ok": True,
            "torrent_id": torrent_id,
            "files": await _torrent_files(hass, torrent_id),
        }
    except (ValueError, RuntimeError, aiohttp.ClientError, TimeoutError) as err:
        return {"ok": False, "torrent_id": torrent_id, "error": str(err)}


def _validate_file_selection(files: list[dict[str, Any]], wanted: list[int]) -> None:
    if not files:
        message = "Torrent metadata is not available yet"
        raise ValueError(message)
    if not wanted or any(
        type(index) is not int or index < 0 or index >= len(files) for index in wanted
    ):
        message = "Choose valid zero-based torrent file indices"
        raise ValueError(message)


def _confirm_file_selection(
    confirmed: list[dict[str, Any]], selected: list[int]
) -> None:
    if sorted(item["index"] for item in confirmed if item.get("wanted")) != selected:
        message = "Transmission did not confirm file selection; torrent remains paused"
        raise ValueError(message)


async def _handle_select_files(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, Any]:
    torrent_id = call.data["torrent_id"]
    session = async_get_clientsession(hass)
    lock = hass.data[DOMAIN].setdefault("file_selection_lock", asyncio.Lock())
    async with lock:
        try:
            files = await _torrent_files(hass, torrent_id)
            wanted = call.data["wanted"]
            _validate_file_selection(files, wanted)
            selected = sorted(set(wanted))
            unwanted = [index for index in range(len(files)) if index not in selected]
            await _transmission_rpc(
                hass, session, "torrent_stop", {"ids": [torrent_id]}
            )
            await _transmission_rpc(
                hass,
                session,
                "torrent_set",
                {
                    "ids": [torrent_id],
                    "files_wanted": selected,
                    "files_unwanted": unwanted,
                },
            )
            confirmed = await _torrent_files(hass, torrent_id)
            _confirm_file_selection(confirmed, selected)
            start = bool(call.data.get("start", False))
            if start:
                await _transmission_rpc(
                    hass, session, "torrent_start", {"ids": [torrent_id]}
                )
        except (ValueError, RuntimeError, aiohttp.ClientError, TimeoutError) as err:
            return {"ok": False, "torrent_id": torrent_id, "error": str(err)}
        else:
            return {
                "ok": True,
                "torrent_id": torrent_id,
                "wanted": selected,
                "started": start,
                "files": confirmed,
            }


async def _handle_verify(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    torrent_id = call.data["torrent_id"]
    try:
        await _torrent_files(hass, torrent_id)
        await _transmission_rpc(
            hass, async_get_clientsession(hass), "torrent_verify", {"ids": [torrent_id]}
        )
    except (ValueError, RuntimeError, aiohttp.ClientError, TimeoutError) as err:
        return {"ok": False, "torrent_id": torrent_id, "error": str(err)}
    else:
        return {"ok": True, "torrent_id": torrent_id}


def _credential_store(cfg: dict[str, Any]) -> CredentialStore:
    return CredentialStore(cfg.get(CONF_CREDENTIALS_FILE, DEFAULT_CREDENTIALS_FILE))


async def _session_status(
    hass: HomeAssistant,
    check_remote: bool = True,  # noqa: FBT001, FBT002 (existing helper interface)
) -> dict[str, Any]:
    """Inspect session without revealing credentials or claiming cookies prove login."""
    cfg = hass.data[DOMAIN]["config"]
    cookie = await _async_read_cookie_header(hass, cfg)
    env = await hass.async_add_executor_job(
        _read_env_values, cfg.get(CONF_ENV_FILE, "/config/.env")
    )
    try:
        credential_status = await hass.async_add_executor_job(
            _credential_store(cfg).status
        )
    except (OSError, ValueError):
        credential_status = {
            "password_saved": False,
            "password_saved_at": None,
            "username": "",
            "credential_error": "Не удалось прочитать сохранённые данные входа.",  # noqa: RUF001 (intentional Russian text)
        }
    path = Path(cfg.get(CONF_COOKIES_FILE, DEFAULT_COOKIES_FILE))

    def cookie_timestamp() -> str | None:
        try:
            return datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
        except OSError:
            return None

    saved_at = await hass.async_add_executor_job(cookie_timestamp)
    status, message = "missing", "Сессия не сохранена. Введите данные входа."
    http_status = None
    evidence = None
    if cookie and not check_remote:
        status, message = "unverified", "Сессия сохранена; вход сейчас не проверялся."
    if cookie and check_remote:
        session = async_get_clientsession(hass)
        url = cfg[CONF_RUTRACKER_URL].rstrip("/") + "/index.php"
        try:
            async with session.get(
                url,
                headers={
                    "User-Agent": cfg.get(CONF_USER_AGENT, DEFAULT_USER_AGENT),
                    "Cookie": cookie,
                },
                timeout=aiohttp.ClientTimeout(total=12),
                allow_redirects=False,
            ) as response:
                http_status = response.status
                body = await response.read()
                text = _decode_http_body(body, response.headers.get("Content-Type", ""))
                status, message = classify_session(http_status, text, response.headers)
                evidence = challenge_evidence(text, response.headers)
        except (aiohttp.ClientError, TimeoutError):
            status, message = classify_session(None)
    return {
        **credential_status,
        "ok": status == "authenticated",
        "status": status,
        "message": message,
        "http_status": http_status,
        "access_stage": "session" if check_remote and cookie else None,
        "challenge_evidence": evidence,
        "cookie_saved": bool(cookie),
        "cookie_saved_at": saved_at,
        "password_configured": bool(
            credential_status["password_saved"] or env.get("RUTRACKER_PASSWORD")
        ),
        "username_configured": bool(
            credential_status.get("username") or env.get("RUTRACKER_USERNAME")
        ),
        "requires_user_verification": status == "requires_user_verification",
        "checked_at": datetime.now(UTC).isoformat()
        if check_remote and cookie
        else None,
    }


# Keep ordered search stages, progress updates, and access-denial exits together.
async def _handle_search(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:  # noqa: C901, PLR0912, PLR0915
    query = call.data["query"].strip()
    tokens = _tokens(query)
    if not tokens:
        return _response(query, "none", [], ["Empty query"], message="Empty query")

    cfg = hass.data[DOMAIN]["config"]
    session = async_get_clientsession(hass)
    forums = _forum_ids(call.data.get("forums"), call.data["media_type"])
    max_results = call.data["max_results"]
    notes: list[str] = []
    candidates: list[Candidate] = []
    seen: set[str] = set()

    cookie_header = await _async_read_cookie_header(hass, cfg)
    _publish_progress(
        hass,
        query,
        "running",
        "Searching RuTracker.org tracker pages...",
        progress_current=0,
        progress_total=max(len(forums), 1),
    )
    tracker_errors: list[str] = []
    if cookie_header:
        for index, forum_id in enumerate(forums, start=1):
            _publish_progress(
                hass,
                query,
                "running",
                f"Searching forum {FORUM_NAMES.get(forum_id, forum_id)}...",
                progress_current=index,
                progress_total=len(forums),
                notes=notes,
            )
            try:
                found = await _search_tracker_page(
                    session, cfg, query, forum_id, cookie_header
                )
                for item in found:
                    if item.topic_id not in seen:
                        seen.add(item.topic_id)
                        candidates.append(item)
            except Exception as err:  # noqa: BLE001 - service should degrade gracefully.
                if isinstance(err, TrackerAccessError):
                    return _search_access_failure(query, err)
                tracker_errors.append(f"forum {forum_id}: {err}")
    else:
        notes.append(
            "RuTracker.org cookies file is missing or empty; "
            "using public Atom feed fallback."
        )

    if tracker_errors:
        notes.append(_summarize_failures("tracker.php", tracker_errors))

    if cookie_header and len(candidates) < max_results:
        _publish_progress(
            hass,
            query,
            "running",
            "Searching global RuTracker.org tracker page...",
            progress_current=len(forums),
            progress_total=len(forums) + 1,
            notes=notes,
        )
        try:
            found = await _search_tracker_page(session, cfg, query, None, cookie_header)
            added = 0
            for item in found:
                if item.topic_id not in seen:
                    seen.add(item.topic_id)
                    candidates.append(item)
                    added += 1
            if added:
                _append_note_once(
                    notes,
                    f"Global RuTracker.org search added {added} fallback candidate(s).",
                )
        except Exception as err:  # noqa: BLE001
            if isinstance(err, TrackerAccessError):
                return _search_access_failure(query, err)
            notes.append(f"global tracker.php fallback: {err}")

    searched_feed = False
    if len(candidates) < max_results:
        searched_feed = True
        for index, forum_id in enumerate(forums, start=1):
            _publish_progress(
                hass,
                query,
                "running",
                f"Searching Atom feed {FORUM_NAMES.get(forum_id, forum_id)}...",
                progress_current=index,
                progress_total=len(forums),
                notes=notes,
            )
            try:
                found = await _search_feed(session, cfg, query, tokens, forum_id)
                for item in found:
                    if item.topic_id not in seen:
                        seen.add(item.topic_id)
                        candidates.append(item)
            except Exception as err:  # noqa: BLE001
                if isinstance(err, TrackerAccessError):
                    return _search_access_failure(query, err)
                notes.append(f"feed forum {forum_id}: {err}")

    sources = {item.source for item in candidates if item.source}
    if searched_feed and "tracker" in sources and "feed" not in sources:
        source = "tracker"
    elif "tracker" in sources and "feed" in sources:
        source = "tracker+feed"
    elif "tracker" in sources:
        source = "tracker"
    elif searched_feed:
        source = "feed"
    else:
        source = "none"

    media_type = call.data["media_type"]
    candidates = [
        item for item in candidates if _looks_like_requested_media(item, media_type)
    ]
    for item in candidates:
        item.score = _score(item, tokens)

    candidates.sort(key=lambda item: item.score, reverse=True)
    candidates = candidates[:max_results]

    _publish_progress(
        hass,
        query,
        "running",
        f"Fetching topic details for {len(candidates)} candidates...",
        source=source,
        results=[item.as_dict() for item in candidates],
        notes=notes,
        progress_current=0,
        progress_total=len(candidates),
    )
    try:
        await _fetch_topic_details(
            session,
            cfg,
            candidates,
            int(call.data["min_seeders"]),
            notes,
            cookie_header,
        )
    except TrackerAccessError as err:
        return _search_access_failure(query, err)

    verify_mode = call.data["verify_mode"]
    if verify_mode == VERIFY_TRANSMISSION:
        await _verify_candidates_with_transmission(
            hass,
            session,
            candidates,
            limit=call.data["verify_limit"],
            timeout=call.data["verify_timeout"],
            query=query,
            source=source,
            notes=notes,
        )
    elif verify_mode == VERIFY_QUICK:
        _publish_progress(
            hass,
            query,
            "running",
            "Running quick verification...",
            source=source,
            results=[item.as_dict() for item in candidates],
            notes=notes,
            progress_current=0,
            progress_total=len(candidates),
        )
        _quick_verify(candidates, int(call.data["min_seeders"]))

    results = [item.as_dict() for item in candidates]
    final_status, final_message = search_failure(
        tracker_errors, bool(cookie_header), len(results)
    )
    return _response(
        query,
        source,
        results,
        notes,
        status=final_status,
        message=final_message,
        selected_result_id=_first_downloadable_id(results),
    )


def _search_access_failure(query: str, error: TrackerAccessError) -> dict[str, Any]:
    return {
        **_response(query, "tracker", [], [], status="error", message=str(error)),
        "access_status": error.access_status,
        "requires_user_verification": error.access_status
        == "requires_user_verification",
    }


# Guard clauses keep each service rejection beside its validation condition.
async def _handle_add(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:  # noqa: PLR0911, PLR0912
    cfg = hass.data[DOMAIN]["config"]
    session = async_get_clientsession(hass)
    cache = hass.data[DOMAIN].get("cache", {})

    result_id = call.data.get("result_id", "").strip()
    topic_id = call.data.get("topic_id", "").strip()
    magnet = call.data.get("magnet", "").strip()
    title = ""

    if not result_id and not topic_id and not magnet:
        result_id = str(hass.data[DOMAIN].get("selected_result_id") or "").strip()

    if (
        not topic_id
        and not result_id
        and magnet.startswith(("http://", "https://"))
        and (parsed_topic_id := _topic_id_from_url(magnet))
    ):
        topic_id = parsed_topic_id
        magnet = ""

    if result_id:
        item = cache.get(result_id)
        if not item:
            return {"ok": False, "error": f"Unknown result_id: {result_id}"}
        if item.get("downloadable") is False:
            return {
                "ok": False,
                "error": (
                    "Selected result is disabled: "
                    f"{item.get('disabled_reason') or 'not downloadable'}"
                ),
                "result_id": result_id,
                "topic_id": str(item.get("topic_id") or topic_id),
            }
        topic_id = str(item.get("topic_id") or topic_id)
        magnet = str(item.get("magnet") or magnet)
        title = str(item.get("title") or "")

    if topic_id and not magnet:
        cookie_header = await _async_read_cookie_header(hass, cfg)
        candidate = Candidate(
            topic_id=topic_id,
            title=title or f"RuTracker.org topic {topic_id}",
            url=f"{cfg[CONF_RUTRACKER_URL].rstrip('/')}/viewtopic.php?t={topic_id}",
        )
        try:
            await _fetch_topic_details(
                session,
                cfg,
                [candidate],
                min_seeders=0,
                notes=[],
                cookie_header=cookie_header,
            )
        except TrackerAccessError as err:
            return {
                "ok": False,
                "error": str(err),
                "access_status": err.access_status,
                "requires_user_verification": err.access_status
                == "requires_user_verification",
            }
        magnet = candidate.magnet
        title = candidate.title

    if not magnet.startswith("magnet:?xt=urn:btih:"):
        return {
            "ok": False,
            "error": "No magnet link is available for the selected result.",
            "result_id": result_id,
            "topic_id": topic_id,
        }

    params: dict[str, Any] = {"filename": magnet, "paused": bool(call.data["paused"])}
    download_dir = call.data.get("download_dir", "").strip()
    if download_dir in {"unknown", "unavailable", "none", "None"}:
        download_dir = ""
    if download_dir and not download_dir.startswith("/"):
        return {
            "ok": False,
            "error": "download_dir must be an absolute path.",
            "result_id": result_id,
            "topic_id": topic_id,
        }
    if download_dir:
        params["download_dir"] = download_dir
    labels = _labels(call.data.get("labels"))
    if labels:
        params["labels"] = labels

    try:
        rpc = await _transmission_rpc(hass, session, "torrent_add", params)
    except (RuntimeError, aiohttp.ClientError, TimeoutError) as err:
        return {
            "ok": False,
            "error": f"Transmission add failed: {err}",
            "result_id": result_id,
            "topic_id": topic_id,
        }
    payload = _rpc_payload(rpc)
    torrent = (
        payload.get("torrent-added")
        or payload.get("torrent-duplicate")
        or payload.get("torrent_added")
        or payload.get("torrent_duplicate")
    )
    if (
        not isinstance(torrent, dict)
        or type(torrent.get("id")) is not int
        or torrent["id"] < 0
        or not isinstance(torrent.get("hashString", torrent.get("hash_string")), str)
        or not torrent.get("hashString", torrent.get("hash_string"))
    ):
        return {
            "ok": False,
            "error": "Transmission did not acknowledge an added or duplicate torrent "
            "with id and hash",
            "result_id": result_id,
            "topic_id": topic_id,
        }
    return {
        "ok": True,
        "torrent_id": torrent["id"],
        "result_id": result_id,
        "topic_id": topic_id,
        "title": title,
        "transmission": payload,
    }


async def _resolve_login_credentials(
    hass: HomeAssistant, cfg: dict[str, Any], data: dict[str, Any]
) -> Any:
    env_values = await hass.async_add_executor_job(
        _read_env_values, cfg.get(CONF_ENV_FILE, "/config/.env")
    )
    store = _credential_store(cfg)
    credentials = await hass.async_add_executor_job(
        store.resolve, data.get("username", ""), data.get("password", ""), env_values
    )
    return credentials, {
        **await hass.async_add_executor_job(store.status),
        "password_save_ok": True,
    }


async def _save_credentials(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """Save locally without attempting login or contacting the tracker."""
    try:
        _credentials, saved_status = await _resolve_login_credentials(
            hass, hass.data[DOMAIN]["config"], call.data
        )
    except (ValueError, OSError) as err:
        return {"ok": False, "password_save_ok": False, "error": str(err)}
    return {"ok": True, **saved_status, "message": "Пароль сохранён на сервере."}


async def _handle_login(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    cfg = hass.data[DOMAIN]["config"]
    try:
        credentials, saved_status = await _resolve_login_credentials(
            hass, cfg, call.data
        )
    except (ValueError, OSError) as err:
        return {"ok": False, "password_save_ok": False, "error": str(err)}
    username, password = credentials.username, credentials.password
    method = call.data.get("method", "http")
    attempts: list[dict[str, Any]] = []

    if method in ("auto", "http"):
        http_result = await _attempt_login(_login_http(cfg, username, password), "http")
        attempts.append(_sanitize_login_attempt(http_result))
        if http_result.get("ok"):
            return {
                **await _store_login_cookies(hass, cfg, http_result, attempts),
                **saved_status,
            }

    if method == "auto" and cfg.get(CONF_FLARESOLVERR_URL, "").strip():
        fs_result = await _attempt_login(
            _login_flaresolverr(cfg, username, password), "flaresolverr"
        )
        attempts.append(_sanitize_login_attempt(fs_result))
        if fs_result.get("ok"):
            return {
                **await _store_login_cookies(hass, cfg, fs_result, attempts),
                **saved_status,
            }

    if method == "browser":
        browser_result = await _attempt_login(
            _login_with_host_browser(hass, cfg, username, password), "browser"
        )
        attempts.append(_sanitize_login_attempt(browser_result))
        if browser_result.get("ok"):
            return {
                **await _store_login_cookies(hass, cfg, browser_result, attempts),
                **saved_status,
            }

    return {
        "ok": False,
        "method": method,
        "error": attempts[-1].get("error", "RuTracker.org login failed")
        if attempts
        else "Unknown login method",
        "status": attempts[-1].get("status", "login_failed")
        if attempts
        else "login_failed",
        "attempts": attempts,
        "requires_user_verification": any(
            attempt.get("requires_user_verification") for attempt in attempts
        ),
        **{
            key: attempts[-1][key]
            for key in (
                "http_status",
                "access_stage",
                "challenge_evidence",
                "password_submitted",
                "checked_at",
            )
            if attempts and key in attempts[-1]
        },
        **saved_status,
    }


async def _attempt_login(coro: Any, method: str) -> dict[str, Any]:
    try:
        return await coro
    except Exception as err:  # noqa: BLE001 - do not expose credential-bearing request data.
        return {
            "ok": False,
            "method": method,
            "status": "network_error",
            "error": f"{type(err).__name__} while contacting the login server",
        }


async def _store_login_cookies(
    hass: HomeAssistant,
    cfg: dict[str, Any],
    result: dict[str, Any],
    attempts: list[dict[str, Any]],
) -> dict[str, Any]:
    cookie_header = str(result.get("cookie_header") or "")
    if not cookie_header:
        return {
            "ok": False,
            "method": result.get("method", "unknown"),
            "error": "Login did not return a cookie header",
            "attempts": attempts,
        }

    path = cfg.get(CONF_COOKIES_FILE, DEFAULT_COOKIES_FILE)
    await hass.async_add_executor_job(_write_cookie_header, path, cookie_header)
    return {
        "ok": True,
        "method": result.get("method", "unknown"),
        "message": result.get("message", "RuTracker.org cookies saved"),
        "cookies_count": _count_cookies(cookie_header),
        "stored_path": path,
        "attempts": attempts,
    }


def _sanitize_login_attempt(result: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in result.items()
        if key != "cookie_header" and value not in ("", None)
    }


async def _login_http(
    cfg: dict[str, Any], username: str, password: str
) -> dict[str, Any]:
    base_url = cfg[CONF_RUTRACKER_URL].rstrip("/")
    login_url = f"{base_url}/login.php"
    headers = {"User-Agent": cfg.get(CONF_USER_AGENT, DEFAULT_USER_AGENT)}
    timeout = aiohttp.ClientTimeout(total=45)
    cookie_jar = aiohttp.CookieJar(unsafe=True)

    async with aiohttp.ClientSession(
        cookie_jar=cookie_jar,
        headers=headers,
        timeout=timeout,
    ) as login_session:
        async with login_session.get(login_url) as resp:
            body = await resp.read()
            login_html = _decode_http_body(body, resp.headers.get("Content-Type", ""))
            state, message = classify_session(resp.status, login_html, resp.headers)
            diagnostics = {
                "http_status": resp.status,
                "access_stage": "login_page",
                "password_submitted": False,
                "challenge_evidence": challenge_evidence(login_html, resp.headers),
                "checked_at": datetime.now(UTC).isoformat(),
            }
            if (
                state == "requires_user_verification"
                or resp.status >= HTTPStatus.BAD_REQUEST
            ):
                return {
                    "ok": False,
                    "method": "http",
                    "status": state,
                    "error": message,
                    "requires_user_verification": state == "requires_user_verification",
                    **diagnostics,
                }

        form_data = _form_inputs(login_html)
        form_data.update(
            {
                "login_username": username,
                "login_password": password,
            }
        )
        form_data.setdefault("login", "1")
        form_data.setdefault("redirect", "index.php")
        action_url = _login_form_action(login_html, login_url)
        if _origin(action_url) != _origin(login_url):
            return {
                "ok": False,
                "method": "http",
                "status": "login_failed",
                "error": "Форма входа указывает на другой сайт; данные не отправлены.",
                **diagnostics,
            }
        async with login_session.post(
            action_url,
            data=form_data,
            headers={"Referer": login_url, "Origin": _origin(login_url), **headers},
        ) as resp:
            body = await resp.read()
            final_url = str(resp.url)
            status = resp.status
            content_type = resp.headers.get("Content-Type", "")
            response_text = _decode_http_body(body, content_type)
            state, message = classify_session(status, response_text, resp.headers)
            diagnostics = {
                "http_status": status,
                "access_stage": "login_submit",
                "password_submitted": True,
                "challenge_evidence": challenge_evidence(response_text, resp.headers),
                "checked_at": datetime.now(UTC).isoformat(),
            }

    if state == "requires_user_verification" or status >= HTTPStatus.BAD_REQUEST:
        return {
            "ok": False,
            "method": "http",
            "status": state,
            "error": message,
            "requires_user_verification": state == "requires_user_verification",
            **diagnostics,
        }

    cookie_header = _cookie_header_from_jar(cookie_jar, base_url)
    if _looks_like_login_page(response_text, final_url):
        return {
            "ok": False,
            "method": "http",
            "status": "login_failed",
            "error": "RuTracker снова показал форму входа. Вход не подтверждён.",
            "cookies_count": _count_cookies(cookie_header),
            **diagnostics,
        }
    if not cookie_header:
        return {
            "ok": False,
            "method": "http",
            "status": "login_failed",
            "error": "RuTracker не вернул cookies сессии. Вход не подтверждён.",
            **diagnostics,
        }

    return {
        "ok": True,
        "method": "http",
        "cookie_header": cookie_header,
        "cookies_count": _count_cookies(cookie_header),
        "message": "HTTP login saved RuTracker.org cookies",
        **diagnostics,
    }


# Each host-login rejection returns its own stable service response.
async def _login_with_host_browser(  # noqa: PLR0911
    hass: HomeAssistant,
    cfg: dict[str, Any],
    username: str,
    password: str,
) -> dict[str, Any]:
    url = str(cfg.get(CONF_HOST_LOGIN_URL) or "").strip()
    token = str(cfg.get(CONF_HOST_ACTIONS_TOKEN) or "").strip()
    if not url:
        return {
            "ok": False,
            "method": "browser",
            "error": "host_login_url is not configured",
        }
    if not token:
        return {
            "ok": False,
            "method": "browser",
            "error": "host_actions_token is not configured",
        }

    session = async_get_clientsession(hass)
    timeout = aiohttp.ClientTimeout(total=120)
    async with session.post(
        url,
        json={"username": username, "password": password},
        headers={"X-HA-Host-Token": token},
        timeout=timeout,
    ) as resp:
        text = await resp.text()
        if resp.status >= HTTPStatus.BAD_REQUEST:
            return {
                "ok": False,
                "method": "browser",
                "error": f"host browser HTTP {resp.status}: {text[:200]}",
            }
        try:
            data = json.loads(text)
        except json.JSONDecodeError as err:
            return {"ok": False, "method": "browser", "error": f"invalid JSON: {err}"}

    if not data.get("ok"):
        return {
            "ok": False,
            "method": "browser",
            "error": data.get("error", "agent-browser login failed"),
            "url": data.get("url"),
            "title": data.get("title"),
        }
    cookie_header = str(data.get("cookie_header") or "")
    if not cookie_header:
        return {
            "ok": False,
            "method": "browser",
            "error": "agent-browser did not return cookies",
            "url": data.get("url"),
            "title": data.get("title"),
        }

    return {
        "ok": True,
        "method": "browser",
        "cookie_header": cookie_header,
        "cookies_count": _count_cookies(cookie_header),
        "message": data.get(
            "message", "agent-browser login saved RuTracker.org cookies"
        ),
        "url": data.get("url"),
        "title": data.get("title"),
    }


# Response fields mirror the existing service response contract.
def _response(  # noqa: PLR0913
    query: str,
    source: str,
    results: list[dict[str, Any]],
    notes: list[str],
    status: str = "done",
    message: str = "",
    progress_current: int = 0,
    progress_total: int = 0,
    selected_result_id: str = "",
) -> dict[str, Any]:
    return {
        "query": query,
        "source": source,
        "searched_at": datetime.now(UTC).isoformat(),
        "status": status,
        "message": message,
        "progress_current": progress_current,
        "progress_total": progress_total,
        "selected_result_id": selected_result_id,
        "results": results,
        "notes": notes,
    }


# Progress updates expose the stable service response fields.
def _publish_progress(  # noqa: PLR0913
    hass: HomeAssistant,
    query: str,
    status: str,
    message: str,
    source: str = "",
    results: list[dict[str, Any]] | None = None,
    notes: list[str] | None = None,
    progress_current: int = 0,
    progress_total: int = 0,
) -> None:
    runtime = hass.data[DOMAIN]
    selected = runtime.get("selected_result_id", "")
    payload = _response(
        query,
        source,
        results
        if results is not None
        else runtime.get("last_response", {}).get("results", []),
        notes
        if notes is not None
        else runtime.get("last_response", {}).get("notes", []),
        status=status,
        message=message,
        progress_current=progress_current,
        progress_total=progress_total,
        selected_result_id=selected,
    )
    runtime["last_response"] = payload
    async_dispatcher_send(hass, SIGNAL_RESULTS_UPDATED)


def _first_downloadable_id(results: list[dict[str, Any]]) -> str:
    for item in results:
        if item.get("downloadable"):
            return str(item.get("id") or "")
    return str(results[0].get("id") or "") if results else ""


async def _search_tracker_page(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    query: str,
    forum_id: int | None,
    cookie_header: str,
) -> list[Candidate]:
    params_data: dict[str, Any] = {"nm": query}
    if forum_id is not None:
        params_data["f"] = forum_id
    params = urlencode(params_data)
    url = f"{cfg[CONF_RUTRACKER_URL].rstrip('/')}/tracker.php?{params}"
    text = await _http_get_text(session, cfg, url, cookie_header=cookie_header)
    state, message = classify_session(200, text)
    if state == "expired":
        raise TrackerAccessError(state, message)
    return _parse_topic_rows(text, forum_id, source="tracker")


async def _search_feed(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    query: str,  # noqa: ARG001 (shared tracker/feed search signature)
    tokens: list[str],
    forum_id: int,
) -> list[Candidate]:
    url = cfg[CONF_FEED_URL].format(forum_id=forum_id)
    text = await _http_get_text(session, cfg, url)
    try:
        root = safe_fromstring(text)
    except DefusedXmlException as err:
        error_message = f"Unsafe Atom feed: {err}"
        raise ET.ParseError(error_message) from err
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    candidates: list[Candidate] = []
    for entry in root.findall("atom:entry", ns):
        title = html.unescape(
            (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
        )
        if not _all_tokens_match(title, tokens):
            continue
        link = ""
        link_el = entry.find("atom:link", ns)
        if link_el is not None:
            link = link_el.attrib.get("href", "")
        topic_id = _topic_id_from_url(link) or _topic_id_from_text(
            entry.findtext("atom:id", default="", namespaces=ns) or ""
        )
        if not topic_id:
            continue
        category = entry.find("atom:category", ns)
        label = category.attrib.get("label", "") if category is not None else ""
        updated = entry.findtext("atom:updated", default="", namespaces=ns) or ""
        candidates.append(
            Candidate(
                topic_id=topic_id,
                title=title,
                forum_id=forum_id,
                forum_name=label,
                url=link,
                updated=updated,
                source="feed",
            )
        )
    return candidates


# Keep per-candidate enrichment and its ordered fallback in one operation.
async def _fetch_topic_details(  # noqa: PLR0913, PLR0912
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    candidates: list[Candidate],
    min_seeders: int,
    notes: list[str],
    cookie_header: str = "",
) -> None:
    retried_without_cookies = False
    for item in candidates:
        if item.url == "":
            item.url = (
                f"{cfg[CONF_RUTRACKER_URL].rstrip('/')}/viewtopic.php?t={item.topic_id}"
            )
        try:
            try:
                text = await _http_get_text(
                    session, cfg, item.url, cookie_header=cookie_header
                )
            except RuntimeError as err:
                if isinstance(err, TrackerAccessError):
                    raise
                if not cookie_header or not _should_retry_without_cookies(err):
                    raise
                text = await _http_get_text_clean(cfg, item.url)
                retried_without_cookies = True
        except Exception as err:
            if isinstance(err, TrackerAccessError):
                raise
            item.downloadable = False
            item.disabled_reason = f"Topic page unavailable: {err}"
            continue

        if magnet := _extract_magnet(text):
            item.magnet = magnet
        else:
            item.downloadable = False
            item.disabled_reason = "Magnet link not found"

        if item.seeders is None:
            item.seeders = _extract_count(text, "Seeders")
        if item.leechers is None:
            item.leechers = _extract_count(text, "Leechers")

        if item.seeders is not None and item.seeders < min_seeders:
            item.downloadable = False
            item.disabled_reason = f"Only {item.seeders} seeders"

    if retried_without_cookies:
        _append_note_once(
            notes,
            "Some RuTracker.org topic pages failed with stored cookies "
            "and were retried without cookies.",
        )

    if candidates and not any(item.magnet for item in candidates):
        notes.append(
            "No magnet links could be extracted from the current candidate set."
        )


def _quick_verify(candidates: Iterable[Candidate], min_seeders: int) -> None:
    for item in candidates:
        if not item.downloadable:
            continue
        if not item.magnet:
            item.downloadable = False
            item.disabled_reason = "Magnet link not available"
        elif item.seeders is not None and item.seeders < min_seeders:
            item.downloadable = False
            item.disabled_reason = f"Only {item.seeders} seeders"


# Keep temporary torrent creation, polling, and cleanup in the existing sequence.
async def _verify_candidates_with_transmission(  # noqa: PLR0913, PLR0912, PLR0915
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    candidates: list[Candidate],
    limit: int,
    timeout: int,  # noqa: ASYNC109 (existing service polling-budget parameter)
    query: str = "",
    source: str = "",
    notes: list[str] | None = None,
) -> None:
    to_check = [item for item in candidates if item.downloadable and item.magnet][
        :limit
    ]
    if not to_check:
        return

    notes = notes or []
    cfg = hass.data[DOMAIN]["config"]
    torrent_ids: dict[int, Candidate] = {}
    remove_ids: list[int] = []
    done: set[int] = set()

    for index, item in enumerate(to_check, start=1):
        if query:
            _publish_progress(
                hass,
                query,
                "running",
                f"Checking tracker availability {index}/{len(to_check)}...",
                source=source,
                results=[candidate.as_dict() for candidate in candidates],
                notes=notes,
                progress_current=index,
                progress_total=len(to_check),
            )
        announce = await _verify_candidate_with_tracker_announce(item)
        if announce["checked"]:
            if announce["alive"]:
                item.downloadable = True
                item.disabled_reason = ""
                if announce["seeders"] is not None:
                    item.seeders = announce["seeders"]
                if announce["leechers"] is not None:
                    item.leechers = announce["leechers"]
            else:
                item.downloadable = False
                item.disabled_reason = announce["reason"]
            continue

        params = {
            "filename": item.magnet,
            "paused": False,
            "download_dir": cfg.get(CONF_TEST_DOWNLOAD_DIR, DEFAULT_TEST_DOWNLOAD_DIR),
            "labels": ["ha-rutracker-check"],
        }
        try:
            payload = _rpc_payload(
                await _transmission_rpc(hass, session, "torrent_add", params)
            )
        except Exception as err:  # noqa: BLE001
            item.downloadable = False
            item.disabled_reason = f"Transmission test add failed: {err}"
            continue

        torrent = (
            payload.get("torrent_added")
            or payload.get("torrent-added")
            or payload.get("torrent_duplicate")
            or payload.get("torrent-duplicate")
        )
        if not torrent:
            item.downloadable = False
            item.disabled_reason = "Transmission did not return a torrent id"
            continue

        torrent_id = int(torrent["id"])
        if "torrent-duplicate" in payload or "torrent_duplicate" in payload:
            item.downloadable = True
            item.disabled_reason = ""
            continue
        # Limits are best effort; verification still polls and cleans up.
        with suppress(Exception):
            await _transmission_rpc(
                hass,
                session,
                "torrent_set",
                {
                    "ids": [torrent_id],
                    "downloadLimited": True,
                    "downloadLimit": 1,
                    "uploadLimited": True,
                    "uploadLimit": 1,
                },
            )
        torrent_ids[torrent_id] = item
        remove_ids.append(torrent_id)

    deadline = time.monotonic() + timeout
    while torrent_ids and len(done) < len(torrent_ids) and time.monotonic() < deadline:
        await asyncio.sleep(1)
        if query:
            _publish_progress(
                hass,
                query,
                "running",
                f"Checking {len(torrent_ids) - len(done)} candidate(s) "
                "in Transmission...",
                source=source,
                results=[candidate.as_dict() for candidate in candidates],
                notes=notes,
                progress_current=len(done),
                progress_total=len(torrent_ids),
            )
        try:
            payload = _rpc_payload(
                await _transmission_rpc(
                    hass,
                    session,
                    "torrent_get",
                    {
                        "ids": list(torrent_ids),
                        "fields": [
                            "id",
                            "name",
                            "hashString",
                            "metadataPercentComplete",
                            "peersConnected",
                            "rateDownload",
                            "errorString",
                            "trackerStats",
                        ],
                    },
                )
            )
        except Exception as err:  # noqa: BLE001
            for item in torrent_ids.values():
                if item.downloadable:
                    item.downloadable = False
                    item.disabled_reason = f"Transmission test poll failed: {err}"
            break

        for torrent in payload.get("torrents", []):
            torrent_id = int(torrent["id"])
            item = torrent_ids.get(torrent_id)
            if item is None or torrent_id in done:
                continue
            if _torrent_looks_alive(torrent):
                item.downloadable = True
                item.disabled_reason = ""
                done.add(torrent_id)
            elif torrent.get("errorString"):
                item.downloadable = False
                item.disabled_reason = str(torrent["errorString"])
                done.add(torrent_id)

    for torrent_id, item in torrent_ids.items():
        if torrent_id not in done:
            item.downloadable = False
            item.disabled_reason = (
                "Transmission test did not fetch metadata or peers in time"
            )

    if remove_ids:
        await _remove_transmission_test_torrents(hass, session, remove_ids)


async def _verify_candidate_with_tracker_announce(item: Candidate) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_tracker_announce_sync, item.magnet)
    except Exception as err:  # noqa: BLE001 - fall back to Transmission verification.
        return {
            "checked": False,
            "alive": False,
            "seeders": None,
            "leechers": None,
            "reason": f"Tracker announce failed: {err}",
        }


def _tracker_announce_sync(magnet: str) -> dict[str, Any]:
    info_hash, trackers = _magnet_info_hash_and_trackers(magnet)
    if not info_hash or not trackers:
        return {
            "checked": False,
            "alive": False,
            "seeders": None,
            "leechers": None,
            "reason": "No HTTP tracker announce URL in magnet",
        }

    last_error = ""
    transport_error = False
    for tracker in trackers[:TRACKER_ANNOUNCE_MAX_TRACKERS]:
        peer_id = b"-HA0001-" + os.urandom(12)
        announce_url = _build_announce_url(tracker, info_hash, peer_id, "started")
        try:
            data = _http_get_bytes(announce_url, timeout=TRACKER_ANNOUNCE_TIMEOUT)
            payload, _offset = _bdecode(data)
            if not isinstance(payload, dict):
                return _announce_result(
                    alive=False, reason="Tracker returned an invalid response"
                )
            if failure := _bvalue_text(payload, b"failure reason"):
                return _announce_result(
                    alive=False, reason=f"Tracker failure: {failure}"
                )

            seeders = _bvalue_int(payload, b"complete")
            leechers = _bvalue_int(payload, b"incomplete")
            peers = payload.get(b"peers")
            peers_count = _peers_count(peers)
            alive = peers_count > 0 or (seeders is not None and seeders > 0)
            if alive:
                _announce_stopped_best_effort(tracker, info_hash, peer_id)
                return {
                    "checked": True,
                    "alive": True,
                    "seeders": seeders,
                    "leechers": leechers,
                    "reason": "",
                }
            last_error = "Tracker announce returned no peers"
        except Exception as err:  # noqa: BLE001 - try the next tracker.
            transport_error = True
            last_error = f"Tracker announce failed: {err}"

    if transport_error and last_error.startswith("Tracker announce failed:"):
        return {
            "checked": False,
            "alive": False,
            "seeders": None,
            "leechers": None,
            "reason": last_error,
        }

    return _announce_result(
        alive=False, reason=last_error or "No tracker announce succeeded"
    )


def _magnet_info_hash_and_trackers(magnet: str) -> tuple[bytes, list[str]]:
    query = parse_qs(urlparse(magnet).query)
    xt_values = query.get("xt") or []
    info_hash = b""
    for xt in xt_values:
        if not xt.lower().startswith("urn:btih:"):
            continue
        value = xt.rsplit(":", 1)[-1].strip()
        if re.fullmatch(r"[0-9a-fA-F]{40}", value):
            info_hash = bytes.fromhex(value)
            break
    trackers = [
        unquote(tracker)
        for tracker in query.get("tr", [])
        if unquote(tracker).startswith(("http://", "https://"))
    ]
    return info_hash, trackers


def _build_announce_url(
    tracker: str, info_hash: bytes, peer_id: bytes, event: str
) -> str:
    separator = "&" if "?" in tracker else "?"
    params = {
        "info_hash": quote_from_bytes(info_hash),
        "peer_id": quote_from_bytes(peer_id),
        "port": "51413",
        "uploaded": "0",
        "downloaded": "0",
        "left": "1",
        "compact": "1",
        "event": event,
        "numwant": "20",
    }
    return (
        tracker
        + separator
        + "&".join(f"{key}={value}" for key, value in params.items())
    )


def _http_get_bytes(url: str, timeout: int) -> bytes:
    request = urllib.request.Request(  # noqa: S310 (configured tracker HTTP client)
        url,
        headers={"User-Agent": "Transmission/4.1.1"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        if response.status >= HTTPStatus.BAD_REQUEST:
            message = f"HTTP {response.status}"
            raise RuntimeError(message)
        return response.read()


def _announce_stopped_best_effort(
    tracker: str, info_hash: bytes, peer_id: bytes
) -> None:
    # A failed stop announcement must not replace the verification result.
    with suppress(Exception):
        _http_get_bytes(
            _build_announce_url(tracker, info_hash, peer_id, "stopped"), timeout=2
        )


# Preserve the helper's positional contract while using named arguments at call sites.
def _announce_result(alive: bool, reason: str) -> dict[str, Any]:  # noqa: FBT001
    return {
        "checked": True,
        "alive": alive,
        "seeders": None,
        "leechers": None,
        "reason": reason,
    }


def _bdecode(data: bytes, offset: int = 0) -> tuple[Any, int]:
    token = data[offset : offset + 1]
    if token == b"i":
        end = data.index(b"e", offset)
        return int(data[offset + 1 : end]), end + 1
    if token == b"l":
        offset += 1
        values = []
        while data[offset : offset + 1] != b"e":
            value, offset = _bdecode(data, offset)
            values.append(value)
        return values, offset + 1
    if token == b"d":
        offset += 1
        values = {}
        while data[offset : offset + 1] != b"e":
            key, offset = _bdecode(data, offset)
            value, offset = _bdecode(data, offset)
            values[key] = value
        return values, offset + 1
    if token.isdigit():
        colon = data.index(b":", offset)
        length = int(data[offset:colon])
        start = colon + 1
        end = start + length
        return data[start:end], end
    message = "Invalid bencode response"
    raise ValueError(message)


def _bvalue_text(payload: dict[Any, Any], key: bytes) -> str:
    value = payload.get(key)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return ""


def _bvalue_int(payload: dict[Any, Any], key: bytes) -> int | None:
    value = payload.get(key)
    return value if isinstance(value, int) else None


def _peers_count(peers: Any) -> int:
    if isinstance(peers, bytes):
        return len(peers) // 6
    if isinstance(peers, list):
        return len(peers)
    return 0


async def _remove_transmission_test_torrents(
    hass: HomeAssistant, session: aiohttp.ClientSession, remove_ids: list[int]
) -> None:
    for attempt in range(TRANSMISSION_REMOVE_ATTEMPTS):
        try:
            await _transmission_rpc(
                hass,
                session,
                "torrent_remove",
                {"ids": remove_ids, "delete_local_data": True},
            )
        except Exception as err:  # noqa: BLE001
            if attempt == TRANSMISSION_REMOVE_ATTEMPTS - 1:
                _LOGGER.warning("Failed to remove RuTracker.org test torrents: %s", err)
                return
            await asyncio.sleep(2)
        else:
            return


def _torrent_looks_alive(torrent: dict[str, Any]) -> bool:
    if float(torrent.get("metadataPercentComplete") or 0) >= 1:
        return True
    if int(torrent.get("peersConnected") or 0) > 0:
        return True
    if int(torrent.get("rateDownload") or 0) > 0:
        return True
    for tracker in torrent.get("trackerStats") or []:
        for key in ("seederCount", "leecherCount", "lastAnnouncePeerCount"):
            try:
                if int(tracker.get(key) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                pass
    return False


async def _transmission_rpc(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    method: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = hass.data[DOMAIN]["config"]
    url = f"http://{cfg[CONF_HOST]}:{cfg[CONF_PORT]}{cfg[CONF_PATH]}"
    # The deployed 4.1 beta exposes RPC 18 with the legacy envelope. Keep field
    # names such as fileStats/downloadDir intact; only known argument keys differ.
    method_names = {
        "torrent_get": "torrent-get",
        "torrent_set": "torrent-set",
        "torrent_add": "torrent-add",
        "torrent_remove": "torrent-remove",
        "torrent_start": "torrent-start",
        "torrent_stop": "torrent-stop",
        "torrent_verify": "torrent-verify",
        "session_get": "session-get",
    }
    argument_names = {
        "download_dir": "download-dir",
        "delete_local_data": "delete-local-data",
        "files_wanted": "files-wanted",
        "files_unwanted": "files-unwanted",
    }
    payload = {
        "method": method_names.get(method, method),
        "arguments": {
            argument_names.get(key, key): value for key, value in (params or {}).items()
        },
    }

    headers = {"Content-Type": "application/json"}
    if sid := hass.data[DOMAIN].get("transmission_session_id"):
        headers["X-Transmission-Session-Id"] = sid

    for _attempt in range(2):
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status == HTTPStatus.CONFLICT:
                sid = resp.headers.get("X-Transmission-Session-Id", "")
                if not sid:
                    message = "Transmission RPC did not provide a session id"
                    raise RuntimeError(message)
                hass.data[DOMAIN]["transmission_session_id"] = sid
                headers["X-Transmission-Session-Id"] = sid
                await resp.read()
                continue
            text = await resp.text()
            if resp.status >= HTTPStatus.BAD_REQUEST:
                message = f"Transmission RPC HTTP {resp.status}"
                raise RuntimeError(message)
            data = json.loads(text)
            if not isinstance(data, dict) or data.get("result") != "success":
                reason = (
                    data.get("result", "invalid response")
                    if isinstance(data, dict)
                    else "invalid response"
                )
                message = f"Transmission RPC {payload['method']}: {reason}"
                raise RuntimeError(message)
            if not isinstance(data.get("arguments"), dict):
                message = "Transmission RPC returned invalid arguments"
                # Keep the existing RPC error type expected by the HA service boundary.
                raise RuntimeError(message)  # noqa: TRY004
            return data
    message = "Transmission RPC session negotiation failed"
    raise RuntimeError(message)


def _rpc_payload(data: dict[str, Any]) -> dict[str, Any]:
    result = data.get("result")
    if isinstance(result, dict):
        return result
    if result == "success":
        return data.get("arguments") or {}
    return data.get("arguments") or {}


async def _http_get_text_direct(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    url: str,
    cookie_header: str = "",
) -> str:
    headers = {"User-Agent": cfg.get(CONF_USER_AGENT, DEFAULT_USER_AGENT)}
    if cookie_header:
        headers["Cookie"] = cookie_header
    timeout = aiohttp.ClientTimeout(total=25)
    async with session.get(url, headers=headers, timeout=timeout) as resp:
        body = await resp.read()
        text = _decode_http_body(body, resp.headers.get("Content-Type", ""))
        state, message = classify_session(resp.status, text, resp.headers)
        if state == "requires_user_verification" or resp.status in {401, 403}:
            raise TrackerAccessError(state, message)
        if resp.status == HTTPStatus.TOO_MANY_REQUESTS:
            access_status = "rate_limited"
            message = "RuTracker ограничил частоту запросов. Повторите позже."
            raise TrackerAccessError(access_status, message)
        if resp.status >= HTTPStatus.BAD_REQUEST:
            message = f"HTTP {resp.status}"
            raise RuntimeError(message)
        return text


async def _http_get_text_clean(cfg: dict[str, Any], url: str) -> str:
    return await asyncio.to_thread(_http_get_text_urllib, cfg, url)


def _http_get_text_urllib(
    cfg: dict[str, Any],  # noqa: ARG001 (shared HTTP helper signature)
    url: str,
) -> str:
    request = urllib.request.Request(  # noqa: S310 (configured tracker HTTP client)
        url,
        headers={
            "User-Agent": FALLBACK_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(request, timeout=25) as response:  # noqa: S310
        body = response.read()
        if response.status >= HTTPStatus.BAD_REQUEST:
            message = f"HTTP {response.status}"
            raise RuntimeError(message)
        return _decode_http_body(body, response.headers.get("Content-Type", ""))


async def _async_read_cookie_header(hass: HomeAssistant, cfg: dict[str, Any]) -> str:
    path = cfg.get(CONF_COOKIES_FILE, DEFAULT_COOKIES_FILE)
    return await hass.async_add_executor_job(_read_cookie_header, path)


def _read_cookie_header(path: str) -> str:
    try:
        content = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not content:
        return ""
    if "\t" not in content and "=" in content:
        return content.replace("\n", "; ")
    parts = []
    for line in content.splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) >= COOKIE_RECORD_FIELD_COUNT:
            parts.append(f"{fields[5]}={fields[6]}")
    return "; ".join(parts)


def _read_env_values(path: str) -> dict[str, str]:
    try:
        content = Path(path).read_text(encoding="utf-8")
    except OSError:
        return {}
    values: dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if (
            len(value) >= MIN_QUOTED_VALUE_LENGTH
            and value[0] == value[-1]
            and value[0] in {"'", '"'}
        ):
            value = value[1:-1]
        values[key] = value
    return values


def _should_retry_without_cookies(err: RuntimeError) -> bool:
    message = str(err)
    retryable_statuses = {500, 502, 503, 520, 521, 522, 523, 524, 525, 526, 530}
    match = re.search(r"HTTP\s+(\d+)", message)
    return bool(match and int(match.group(1)) in retryable_statuses)


def _append_note_once(notes: list[str], note: str) -> None:
    if note not in notes:
        notes.append(note)


def _summarize_failures(label: str, failures: list[str]) -> str:
    preview = "; ".join(failures[:FAILURE_PREVIEW_LIMIT])
    suffix = (
        ""
        if len(failures) <= FAILURE_PREVIEW_LIMIT
        else f"; +{len(failures) - FAILURE_PREVIEW_LIMIT} more"
    )
    return (
        f"{label} failed for {len(failures)} forum(s); "
        f"using fallback. {preview}{suffix}"
    )


def _write_cookie_header(path: str, cookie_header: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(cookie_header.strip() + "\n", encoding="utf-8")
    with suppress(OSError):
        target.chmod(0o600)


def _cookie_header_from_jar(cookie_jar: aiohttp.CookieJar, url: str) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    for name, morsel in cookie_jar.filter_cookies(url).items():
        if name in seen:
            continue
        seen.add(name)
        parts.append(f"{name}={morsel.value}")
    if parts:
        return "; ".join(parts)

    for morsel in cookie_jar:
        name = getattr(morsel, "key", "")
        value = getattr(morsel, "value", "")
        if not name or name in seen:
            continue
        seen.add(name)
        parts.append(f"{name}={value}")
    return "; ".join(parts)


def _score(item: Candidate, tokens: list[str]) -> float:
    title = _norm(item.title)
    score = 0.0
    if all(token in title for token in tokens):
        score += 50
    phrase = " ".join(tokens)
    if phrase and phrase in title:
        score += 40
    if item.forum_id in (842, 1803, 2366):
        score += 10
    if item.approved is True:
        score += 8
    if item.seeders is not None:
        score += min(25, math.log(item.seeders + 1) * 7)
    if "сезоны" in title or re.search(r"\bсезон\s+1\s+\d{1,2}\b", title):  # noqa: RUF001 (intentional Russian text)
        score += 25
    if re.search(r"\bсерии\s+1\s+\d{3}\b", title):  # noqa: RUF001 (intentional Russian text)
        score += 10
    if any(
        word in title for word in ["web dl", "webdl", "web dlrip", "web-dl", "hdtv"]
    ):
        score += 5
    if any(
        word in title for word in ["1080", "2160", "uhd", "hdr", "blu ray", "bdrip"]
    ):
        score += 8
    if any(word in title for word in ["camrip", "ts", "telesync", "sample", "trailer"]):
        score -= 30
    return score


async def _flaresolverr_request(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    url: str,
    *,
    post_data: str | None = None,
    cookie_header: str = "",
) -> dict[str, Any]:
    endpoint = cfg.get(CONF_FLARESOLVERR_URL, "").strip()
    if not endpoint:
        message = "flaresolverr_url is not configured"
        raise RuntimeError(message)

    payload: dict[str, Any] = {
        "cmd": "request.post" if post_data is not None else "request.get",
        "url": url,
        "maxTimeout": 60000,
    }
    if post_data is not None:
        payload["postData"] = post_data
    if cookie_header:
        payload["cookies"] = _parse_cookies_for_flaresolverr(cookie_header)

    timeout = aiohttp.ClientTimeout(total=65)
    async with session.post(endpoint, json=payload, timeout=timeout) as resp:
        data = await resp.json(content_type=None)
        if (
            resp.status >= HTTPStatus.BAD_REQUEST
            or not isinstance(data, dict)
            or data.get("status") != "ok"
        ):
            message = f"FlareSolverr request failed (HTTP {resp.status})"
            raise RuntimeError(message)
        solution = data.get("solution")
        if not isinstance(solution, dict):
            message = "FlareSolverr returned an invalid solution"
            raise TypeError(message)
        return solution


async def _login_flaresolverr(
    cfg: dict[str, Any], username: str, password: str
) -> dict[str, Any]:
    base_url = cfg[CONF_RUTRACKER_URL].rstrip("/")
    login_url = f"{base_url}/login.php"
    timeout = aiohttp.ClientTimeout(total=70)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        get_sol = await _flaresolverr_request(session, cfg, login_url)
        login_html = get_sol.get("response", "")
        initial_cookies = _cookie_header_from_flaresolverr(get_sol.get("cookies", []))

        form_data = _form_inputs(login_html)
        form_data.update({"login_username": username, "login_password": password})
        form_data.setdefault("login", "1")
        form_data.setdefault("redirect", "index.php")
        action_url = _login_form_action(login_html, login_url)
        if _origin(action_url) != _origin(login_url):
            return {
                "ok": False,
                "method": "flaresolverr",
                "status": "login_failed",
                "error": (
                    "Login form points to another site; credentials were not sent."
                ),
            }

        post_sol = await _flaresolverr_request(
            session,
            cfg,
            action_url,
            post_data=urlencode(form_data),
            cookie_header=initial_cookies,
        )
        response_text = post_sol.get("response", "")
        cookie_header = _cookie_header_from_flaresolverr(post_sol.get("cookies", []))

    state, message = classify_session(
        post_sol.get("status"), response_text, post_sol.get("headers")
    )
    if state != "authenticated":
        return {
            "ok": False,
            "method": "flaresolverr",
            "status": state,
            "error": message,
            "requires_user_verification": state == "requires_user_verification",
            "cookies_count": _count_cookies(cookie_header),
        }
    if not cookie_header:
        return {
            "ok": False,
            "method": "flaresolverr",
            "status": "login_failed",
            "error": "no cookies returned",
        }
    return {
        "ok": True,
        "method": "flaresolverr",
        "cookie_header": cookie_header,
        "cookies_count": _count_cookies(cookie_header),
        "message": "FlareSolverr login saved RuTracker.org cookies",
    }


def _validated_solver_page(solution: dict[str, Any]) -> str:
    """Refuse failed or malformed target pages despite a successful solver envelope."""
    status = solution.get("status")
    text = solution.get("response")
    headers = solution.get("headers")
    if (
        type(status) is not int
        or not isinstance(text, str)
        or not text.strip()
        or (
            headers is not None
            and (
                not isinstance(headers, dict)
                or any(
                    not isinstance(key, str) or not isinstance(value, str)
                    for key, value in headers.items()
                )
            )
        )
    ):
        message = "FlareSolverr returned an invalid target response"
        access_status = "unverified"
        raise TrackerAccessError(access_status, message)
    state, message = classify_session(status, text, headers)
    if state in {"requires_user_verification", "blocked", "expired"}:
        raise TrackerAccessError(state, message)
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        message = "RuTracker ограничил частоту запросов. Повторите позже."
        access_status = "rate_limited"
        raise TrackerAccessError(access_status, message)
    if not HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES:
        message = f"FlareSolverr target returned HTTP {status}"
        access_status = "unverified"
        raise TrackerAccessError(access_status, message)
    return text


async def _http_get_text(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    url: str,
    cookie_header: str = "",
) -> str:
    # Access denials and transport errors keep their original meaning and route.
    text = await _http_get_text_direct(session, cfg, url, cookie_header)
    flaresolverr_url = cfg.get(CONF_FLARESOLVERR_URL, "").strip()
    if (
        flaresolverr_url
        and session is not None
        and _looks_like_cloudflare_challenge(text)
    ):
        solution = await _flaresolverr_request(
            session, cfg, url, cookie_header=cookie_header
        )
        return _validated_solver_page(solution)
    return text
