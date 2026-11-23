# Copyright (c) 2026 Alex Mextner
"""Private accepted-control telemetry for the scoped smart-home event bridge."""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import time
import uuid
from pathlib import Path

VERSION = 3
KEY_BYTES = 32
KEY_MODE = 0o600
LOGGER = logging.getLogger("music_assistant.ha_recovery_intent")
LOG_FORMATS = {
    "HA_RECOVERY_INTENT": "HA_RECOVERY_INTENT %s",
    "HA_RECOVERY_HASS_ORIGIN": "HA_RECOVERY_HASS_ORIGIN %s",
}
KEY_PATH = Path(tempfile.gettempdir()) / f"ha-recovery-intent-{os.getuid()}.key"
IDENTITY = re.compile(r"[A-Za-z0-9_.:-]{1,160}\Z")
CONTROLS = {
    "stop",
    "pause",
    "play",
    "play_pause",
    "resume",
    "next",
    "previous",
    "skip",
    "seek",
    "clear",
    "play_index",
    "play_media",
    "select_source",
    "power",
    "volume_mute",
    "volume_set",
    "transfer",
}
MAX_HA_TARGETS = 64
HA_SERVICES = {
    "media_stop",
    "media_pause",
    "media_play",
    "media_play_pause",
    "media_next_track",
    "media_previous_track",
    "play_media",
    "media_seek",
    "turn_off",
    "turn_on",
    "volume_set",
    "volume_mute",
    "select_source",
}


def create_signing_key() -> None:
    """Publish a complete private key with an exclusive link; never replace one."""
    descriptor, name = tempfile.mkstemp(dir=KEY_PATH.parent, prefix=".ha-intent-key-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(secrets.token_bytes(KEY_BYTES))
            stream.flush()
            os.fsync(stream.fileno())
        with contextlib.suppress(FileExistsError):
            os.link(temporary, KEY_PATH)
    finally:
        temporary.unlink(missing_ok=True)


def read_signing_key() -> bytes:
    """Share one owned container-local key across MA and the read-only collector."""
    try:
        descriptor = os.open(KEY_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        create_signing_key()
        descriptor = os.open(KEY_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != KEY_MODE
        ):
            message = "untrusted_intent_key"
            raise PermissionError(message)
        key = stream.read(KEY_BYTES + 1)
    if len(key) != KEY_BYTES:
        message = "invalid_intent_key"
        raise ValueError(message)
    return key


def log_record(marker: str, payload: dict) -> None:
    """Authenticate only minimal telemetry, without changing ordinary MA logs."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    signature = hmac.digest(
        read_signing_key(), marker.encode() + b"\0" + encoded, "sha256"
    ).hex()
    LOGGER.info(LOG_FORMATS[marker], json.dumps({**payload, "signature": signature}))


def log_hass_origin(result: object, domain: str, service: str, target: object) -> None:
    """Correlate successful MA-origin HA calls using HA's exact returned context."""
    try:
        if (
            domain != "media_player"
            or service not in HA_SERVICES
            or not isinstance(result, dict)
        ):
            return
        context = result.get("context")
        if (
            not isinstance(context, dict)
            or not isinstance(context.get("id"), str)
            or not IDENTITY.fullmatch(context["id"])
        ):
            return
        if not isinstance(target, dict):
            return
        entities = target.get("entity_id")
        if isinstance(entities, str):
            entities = [entities]
        if (
            not isinstance(entities, list)
            or not entities
            or len(entities) > MAX_HA_TARGETS
            or not all(
                isinstance(entity, str)
                and entity.startswith("media_player.")
                and IDENTITY.fullmatch(entity)
                for entity in entities
            )
        ):
            return
        log_record(
            "HA_RECOVERY_HASS_ORIGIN",
            {
                "context_id": context["id"],
                "domain": domain,
                "service": service,
                "entity_ids": sorted(set(entities)),
            },
        )
    except Exception:  # noqa: BLE001 - optional provenance cannot alter HA service results.
        return


def intent_payload(command: str, args: dict, state_getter: object) -> dict | None:
    """Validate target access with the existing permission-aware getter."""
    prefix, _, name = command.rpartition("/")
    if prefix not in {"players/cmd", "player_queues"} or name not in CONTROLS:
        return None
    target = args.get("player_id") if prefix == "players/cmd" else args.get("queue_id")
    if not isinstance(target, str) or not IDENTITY.fullmatch(target):
        return None
    state = state_getter(target)
    if state is None or not state.enabled:
        return None
    return {
        "command": command,
        "player_ids": [target] if prefix == "players/cmd" else [],
        "queue_ids": [target] if prefix == "player_queues" else [],
        "correlation": uuid.uuid4().hex,
        "observed_at": time.time(),
    }


def begin_intent(
    mass: object, command: str, args: dict, message_id: object = None
) -> dict | None:
    """Log a validated pending request before effects; never alter authorization."""
    try:
        from music_assistant.controllers.players.helpers import (  # noqa: PLC0415 - native optional runtime.
            is_own_client_player,
        )
        from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415 - native optional runtime.
            get_current_user,
        )

        user = get_current_user()
        if user is None:
            return None

        def allowed_state(target: str) -> object:
            player = mass.players.get_player(target)
            if player and player.protocol_parent_id:
                player = mass.players.get_player(player.protocol_parent_id)
            if player is None:
                return None
            if (
                user.player_filter
                and player.player_id not in user.player_filter
                and not is_own_client_player(player)
            ):
                return None
            return mass.players.get_player_state(player.player_id)

        payload = intent_payload(command, args, allowed_state)
        if payload:
            if isinstance(message_id, str) and re.fullmatch(
                r"ha-recovery:[a-f0-9]{32}", message_id
            ):
                payload["origin_tag"] = message_id
            log_record("HA_RECOVERY_INTENT", {**payload, "phase": "pending"})
    except Exception:  # noqa: BLE001 - telemetry cannot alter command authorization or results.
        # Telemetry must not weaken permission checks or break a command. A missing
        # record is conservatively handled by the event consumer's quiet guards.
        return None
    else:
        return payload


def finish_intent(payload: dict | None) -> None:
    """Only a successfully completed API handler produces accepted telemetry."""
    try:
        if payload:
            log_record("HA_RECOVERY_INTENT", {**payload, "phase": "accepted"})
    except Exception:  # noqa: BLE001 - optional telemetry cannot change a successful command result.
        return
