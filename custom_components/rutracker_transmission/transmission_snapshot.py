"""Expose immutable torrent identities using the selected native HA connection."""

from __future__ import annotations

import base64
import re
from functools import partial
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qs, urlsplit

import voluptuous as vol
from homeassistant.components.transmission.helpers import format_torrent
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_get_config_entry
from transmission_rpc import TransmissionError

from .const import DEFAULT_TRANSMISSION_PATH, DEFAULT_TRANSMISSION_PORT, DOMAIN

if TYPE_CHECKING:
    from homeassistant.components.transmission.coordinator import (
        TransmissionConfigEntry,
        TransmissionDataUpdateCoordinator,
    )
    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse

RPC_TIMEOUT = 10
_HASH_PATTERN = re.compile(r"[0-9a-fA-F]{40}")
_ENTRY_REQUIRED = "transmission_entry_required"
_HASH_REQUIRED = "transmission_hash_required"
_ACTION_INVALID = "transmission_action_invalid"
_RPC_FAILED = "transmission_request_failed"
_MAGNET_CONFLICT = "Conflicting BTIH values in magnet link."


def creation_hash(magnet: str) -> str:
    """Require one canonical BTIH identity before locking or submitting a magnet."""
    digests: set[str] = set()
    for urn in parse_qs(urlsplit(magnet).query).get("xt", []):
        if not urn.lower().startswith("urn:btih:"):
            continue
        digest = urn[9:].upper()
        if re.fullmatch(r"[A-Z2-7]{32}", digest):
            digest = base64.b32decode(digest).hex()
        digests.add(digest.lower())
    if len(digests) > 1:
        raise ValueError(_MAGNET_CONFLICT)
    return next(iter(digests), "")


def _coordinator(call: ServiceCall) -> TransmissionDataUpdateCoordinator:
    """Require the named, loaded native Transmission entry without fallback."""
    entry_id = call.data.get("entry_id")
    if not isinstance(entry_id, str) or not entry_id.strip():
        raise ServiceValidationError(_ENTRY_REQUIRED)
    entry = cast(
        "TransmissionConfigEntry",
        async_get_config_entry(call.hass, "transmission", entry_id),
    )
    return entry.runtime_data


def torrent_hash(value: object) -> str:
    """Return a normalized full infohash, never a reusable numeric torrent id."""
    if not isinstance(value, str) or not _HASH_PATTERN.fullmatch(value):
        return ""
    return value.lower()


async def async_get_torrents(call: ServiceCall) -> ServiceResponse:
    """Return rows and their immutable hashes from the same native RPC snapshot."""
    coordinator = _coordinator(call)
    native_url = getattr(coordinator.api, "url", "")
    try:
        torrents = await call.hass.async_add_executor_job(
            partial(coordinator.api.get_torrents, timeout=RPC_TIMEOUT)
        )
    except (TransmissionError, OSError):
        raise HomeAssistantError(_RPC_FAILED) from None
    return {
        "playback_supported": (
            native_url == getattr(coordinator.api, "url", "")
            and _playback_supported(call.hass, native_url)
        ),
        "torrents": [
            {
                **format_torrent(torrent),
                "hash_string": torrent_hash(torrent.hashString),
                "error_string": torrent.error_string,
            }
            for torrent in torrents
        ],
    }


def _playback_supported(hass: HomeAssistant, native_url: object) -> bool:
    """Enable local playback only for the actual selected native RPC endpoint."""
    cfg = getattr(hass, "data", {}).get(DOMAIN, {}).get("config", {})
    bridge_url = cfg.get("media_bridge_url")
    if (
        not isinstance(native_url, str)
        or not isinstance(bridge_url, str)
        or not cfg.get("media_bridge_token")
    ):
        return False
    try:
        native = urlsplit(native_url)
        bridge = urlsplit(bridge_url)
        return bool(
            bridge.scheme in {"http", "https"}
            and bridge.hostname
            and not (
                bridge.username or bridge.password or bridge.query or bridge.fragment
            )
            and bridge.path in {"", "/"}
            and bridge.port != 0
            and native.scheme == "http"
            and native.hostname == bridge.hostname
            and native.port == DEFAULT_TRANSMISSION_PORT
            and native.path == DEFAULT_TRANSMISSION_PATH
            and not (native.query or native.fragment)
        )
    except ValueError:
        return False


async def async_torrent_action(call: ServiceCall) -> ServiceResponse:
    """Mutate only the exact hash supplied by the user's displayed snapshot."""
    coordinator = _coordinator(call)
    infohash = torrent_hash(call.data.get("torrent_hash"))
    if not infohash:
        raise ServiceValidationError(_HASH_REQUIRED)
    action = call.data.get("action")
    methods = {
        "start": coordinator.api.start_torrent,
        "stop": coordinator.api.stop_torrent,
        "remove": partial(coordinator.api.remove_torrent, delete_data=False),
    }
    if action not in methods:
        raise ServiceValidationError(_ACTION_INVALID)
    try:
        # Pass the hash through unchanged. Resolving it to a numeric id would
        # reintroduce the remove/re-add race between validation and mutation.
        await call.hass.async_add_executor_job(
            partial(methods[action], infohash, timeout=RPC_TIMEOUT)
        )
    except (TransmissionError, OSError):
        raise HomeAssistantError(_RPC_FAILED) from None
    return {"ok": True, "torrent_hash": infohash, "action": action}


def async_setup_snapshot_services(hass: HomeAssistant) -> None:
    """Register services with the same entry validation as native Transmission."""
    hass.services.async_register(
        DOMAIN,
        "get_torrents",
        async_get_torrents,
        schema=vol.Schema({vol.Required("entry_id"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "torrent_action",
        async_torrent_action,
        schema=vol.Schema(
            {
                vol.Required("entry_id"): cv.string,
                vol.Required("torrent_hash"): cv.string,
                vol.Required("action"): vol.In(["start", "stop", "remove"]),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
