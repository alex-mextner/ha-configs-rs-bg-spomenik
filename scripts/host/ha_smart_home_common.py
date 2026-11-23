#!/usr/bin/env python3
# Copyright (c) 2026 Alex Mextner
"""Local credentials, sanitized playback evidence and bounded HTTP commands."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
import uuid
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

HA = "http://127.0.0.1:8123"
MA = "http://127.0.0.1:8095"
HOME = Path.home()
CONFIG = HOME / ".config/ha-smart-home-recovery/config.json"
LOCAL_STATE = Path(
    os.environ.get(
        "HA_SMART_HOME_EVENT_STATE", str(HOME / ".local/state/ha-smart-home-events")
    )
)
MAINTENANCE = HOME / ".ma-maintenance.lock"
HA_MAINTENANCE = HOME / ".ha-maintenance.lock"
QUASAR = "http://192.168.0.56:31116"
ENTRIES = HOME / "homeassistant/.storage/core.config_entries"
MAX_RESPONSE = 4 * 1024 * 1024
MAX_HARDWARE_RESPONSE = 65536
MAX_MARKER = 8192
PROCESS_START_INDEX = 19
IDENTITY = re.compile(r"[A-Za-z0-9_.:-]{1,160}\Z")
ENDING_COMMANDS = {
    "stop",
    "pause",
    "clear",
    "next",
    "previous",
    "skip",
    "play_index",
    "play_media",
    "select_source",
    "transfer",
    "media_stop",
    "media_pause",
    "media_next_track",
    "media_previous_track",
    "turn_off",
}


def ending_intent(payload: dict) -> bool:
    """Only completed stop/source changes can end an available playback incident."""
    command = payload.get("command")
    return (
        payload.get("phase") in {"accepted", "observed"}
        and isinstance(command, str)
        and command.rsplit("/", 1)[-1].removeprefix("ha:") in ENDING_COMMANDS
    )


def identity(value: object) -> str | None:
    """Admit bounded opaque identifiers, never paths, URLs or raw messages."""
    return value if isinstance(value, str) and IDENTITY.fullmatch(value) else None


def durable_delivery(receipt: dict, source: str, event_id: str) -> bool:
    """Validate the shared spool's exact immutable-envelope acknowledgement."""
    return (
        protocol_v1(receipt)
        and receipt.get("durable") is True
        and receipt.get("source") == source
        and receipt.get("event_id") == event_id
        and receipt.get("status") in {"pending", "launched", "delivered", "recorded"}
        and isinstance(receipt.get("digest"), str)
        and re.fullmatch(r"[a-f0-9]{64}", receipt["digest"]) is not None
    )


def protocol_v1(message: object) -> bool:
    """Accept only the frozen shared subscription protocol, not boolean aliases."""
    return (
        isinstance(message, dict)
        and type(message.get("protocol_version")) is int
        and message["protocol_version"] == 1
    )


def maintenance_status(path: Path | None = None) -> str:
    """Combine explicit HA/MA ownership; an unmarked outage is not planned."""
    statuses = {
        lock_status(item)
        for item in ([path] if path else [MAINTENANCE, HA_MAINTENANCE])
    }
    return next(
        value for value in ("active", "unknown", "stale", "absent") if value in statuses
    )


def lock_status(path: Path) -> str:
    """Recognize the existing exclusive-create owner without deleting its lock."""
    try:
        raw, _ = marker_snapshot(path)
        text = raw.decode()
    except FileNotFoundError:
        return "absent"
    except (OSError, ValueError):
        return "unknown"
    if text.startswith("{"):
        return structured_owner_status(text)
    return legacy_owner_status(text)


def marker_snapshot(path: Path) -> tuple[bytes, tuple[int, int]]:
    """Read a bounded owned regular marker without following or blocking on files."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o022
            or metadata.st_size > MAX_MARKER
        ):
            message = "maintenance_marker_untrusted"
            raise ValueError(message)
        raw = os.read(descriptor, MAX_MARKER + 1)
        if len(raw) > MAX_MARKER:
            message = "maintenance_marker_oversized"
            raise ValueError(message)
        return raw, (metadata.st_dev, metadata.st_ino)
    finally:
        os.close(descriptor)


def host_authority() -> str:
    """Bind reclaim decisions to this installation, not a reusable hostname."""
    machine = Path("/etc/machine-id").read_text().strip()
    if re.fullmatch(r"[a-f0-9]{32}", machine) is None:
        message = "host_authority_unavailable"
        raise ValueError(message)
    return hashlib.sha256(machine.encode()).hexdigest()


def process_start(pid: int) -> str:
    """Read the Linux process incarnation without relying on command-name matching."""
    raw = (Path("/proc") / str(pid) / "stat").read_text()
    fields = raw.rsplit(") ", 1)[-1].split()
    if (
        len(fields) <= PROCESS_START_INDEX
        or not fields[PROCESS_START_INDEX].isdecimal()
    ):
        message = "process_identity_unavailable"
        raise ValueError(message)
    return fields[PROCESS_START_INDEX]


def maintenance_owner() -> dict:
    """Create the exact local owner identity used by the scoped restart helper."""
    return {
        "schema_version": 1,
        "owner": "smart-home-maintenance",
        "host_id": host_authority(),
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "pid": os.getpid(),
        "process_start": process_start(os.getpid()),
        "nonce": uuid.uuid4().hex,
    }


def valid_owner(owner: object) -> bool:
    """Foreign, manual or malformed ownership never grants reclaim authority."""
    return (
        isinstance(owner, dict)
        and type(owner.get("schema_version")) is int
        and owner["schema_version"] == 1
        and owner.get("owner") == "smart-home-maintenance"
        and isinstance(owner.get("host_id"), str)
        and re.fullmatch(r"[a-f0-9]{64}", owner["host_id"]) is not None
        and isinstance(owner.get("boot_id"), str)
        and re.fullmatch(r"[a-f0-9-]{36}", owner["boot_id"]) is not None
        and type(owner.get("pid")) is int
        and owner["pid"] > 0
        and isinstance(owner.get("process_start"), str)
        and owner["process_start"].isdecimal()
        and isinstance(owner.get("nonce"), str)
        and re.fullmatch(r"[a-f0-9]{32}", owner["nonce"]) is not None
    )


def structured_owner_status(raw: str) -> str:
    """Only this host's prior boot or ended exact process proves stale ownership."""
    try:
        owner = json.loads(raw)
        if not valid_owner(owner) or owner["host_id"] != host_authority():
            return "unknown"
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if owner["boot_id"] != boot:
            return "stale"
        try:
            current = process_start(owner["pid"])
        except FileNotFoundError:
            return "stale"
        return "active" if current == owner["process_start"] else "stale"
    except (OSError, ValueError):
        return "unknown"


def legacy_owner_status(raw: str) -> str:
    """Preserve observation of the existing MA account/deployment lock formats."""
    owner = re.fullmatch(
        r"owner=chatgpt-ma-reconnect pid=([1-9][0-9]*) id=[a-f0-9-]+\n?", raw
    )
    expected = b"deploy_reviewed.py"
    if owner is None:
        owner = re.fullmatch(
            r"owner=music-accounts pid=([1-9][0-9]*) since=[^\n ]+ cmd=[^\n]*\n?", raw
        )
        expected = b"ma_accounts.sh"
    if owner is None:
        owner = re.fullmatch(
            r"owner=smart-home-maintenance pid=([1-9][0-9]*) id=[a-f0-9]+\n?", raw
        )
        expected = b"ha_smart_home_maintenance.py"
    if not owner:
        return "unknown"
    process = Path("/proc") / owner[1] / "cmdline"
    try:
        command = process.read_bytes()
    except FileNotFoundError:
        return "stale"
    except OSError:
        return "unknown"
    return "active" if expected in command else "stale"


def hardware_state(physical_id: str) -> dict | None:
    """Read the exact connected studio's hardware state, never a sibling protocol."""
    if physical_id != "M00ZRW3008RAJG":
        return None
    request = Request(QUASAR + "/devices/" + physical_id + "/state")  # noqa: S310 - fixed local bridge and exact verified device.
    with build_opener(NoRedirect()).open(request, timeout=2) as response:
        raw = response.read(MAX_HARDWARE_RESPONSE + 1)
    if len(raw) > MAX_HARDWARE_RESPONSE:
        return None
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("deviceId") != physical_id:
        return None
    state = data.get("deviceState")
    if not isinstance(state, dict) or type(state.get("SoundMuted")) is not bool:
        return None
    level = state.get("SoundLevel")
    return {
        "physical_id": physical_id,
        "muted": state["SoundMuted"],
        "level": level if type(level) is int else None,
    }


def active_claim(claim: dict) -> bool:
    """Private action markers expire in the exact producer boot's uptime."""
    return (
        claim.get("boot_id")
        == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        and claim.get("clock") == "boot_monotonic"
        and type(claim.get("expires")) in (int, float)
        and claim["expires"] >= time.monotonic()
    )


def atomic_json(path: Path, value: dict) -> None:
    """Durably replace one private state file before external effects."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(
        dir=path.parent, prefix=path.name + ".", suffix=".pending"
    )
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class NoRedirect(HTTPRedirectHandler):
    """Prevent credentials from following any redirect."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        """Reject redirects before any authentication header can be forwarded."""
        msg = "redirect_refused"
        raise RuntimeError(msg)


def request_json(
    url: str,
    token: str | None = None,
    payload: dict | None = None,
    *,
    deadline_seconds: int = 4,
) -> object:
    """Call only the two fixed local services with bounded responses."""
    if not url.startswith((HA + "/", MA + "/")):
        msg = "unsupported_origin"
        raise ValueError(msg)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(  # noqa: S310 - only fixed local HTTP origins accepted above.
        url,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers=headers,
    )
    with build_opener(NoRedirect()).open(request, timeout=deadline_seconds) as response:
        data = response.read(MAX_RESPONSE + 1)
    if len(data) > MAX_RESPONSE:
        msg = "oversized_response"
        raise ValueError(msg)
    return json.loads(data) if data else None


def ha_token() -> str:
    """Read the existing credential locally without shell evaluation."""
    for line in (HOME / ".env").read_text().splitlines():
        key, separator, value = line.strip().removeprefix("export ").partition("=")
        if separator and key.strip() == "HA_TOKEN":
            token = value.strip().strip("'\"")
            if token:
                return token
    msg = "ha_credential_missing"
    raise RuntimeError(msg)


def ma_token() -> str:
    """Read the existing integration token; never change HA internal storage."""
    entries = json.loads(ENTRIES.read_text())["data"]["entries"]
    entry = next((e for e in entries if e.get("domain") == "music_assistant"), {})
    token = entry.get("data", {}).get("token")
    if not isinstance(token, str) or not token:
        msg = "ma_credential_missing"
        raise RuntimeError(msg)
    return token


def ma_command(
    command: str,
    args: dict | None = None,
    *,
    deadline_seconds: int = 4,
    message_id: str | None = None,
) -> object:
    """Use the supported authenticated Music Assistant JSON API."""
    result = request_json(
        MA + "/api",
        ma_token(),
        {
            "command": command,
            "args": args or {},
            **({"message_id": message_id} if message_id else {}),
        },
        deadline_seconds=deadline_seconds,
    )
    if isinstance(result, dict) and result.get("error"):
        msg = "ma_command_failed"
        raise RuntimeError(msg)
    return result


def item_identity(media: object) -> str | None:
    """Return a queue item ID or opaque URI digest without exporting its URI."""
    if not isinstance(media, dict):
        return None
    item = identity(media.get("queue_item_id"))
    if item:
        return item
    uri = media.get("uri")
    return (
        hashlib.sha256(uri.encode()).hexdigest()
        if isinstance(uri, str) and uri
        else None
    )


def normalize_queue(raw: dict) -> dict:
    """Keep queue identity and its exact current stream provider, never media URLs."""
    item = raw.get("current_item")
    details = item.get("streamdetails") if isinstance(item, dict) else None
    return {
        "id": identity(raw.get("queue_id")),
        "state": raw.get("state"),
        "item_id": item_identity(item),
        "source_provider": identity(details.get("provider"))
        if isinstance(details, dict)
        else None,
    }


def refresh_queue_sources(players: dict, queue: dict) -> list[str]:
    """Apply source metadata only to the same observed queue item."""
    changed = []
    if not queue.get("item_id") or "source_provider" not in queue:
        return changed
    for pid, player in players.items():
        if (player.get("queue_id"), player.get("item_id")) != (
            queue.get("id"),
            queue["item_id"],
        ):
            continue
        source = queue.get("source_provider") or player.get("source_domain")
        if source != player.get("source_provider"):
            player["source_provider"] = source
            changed.append(pid)
    return changed


def normalize_player(raw: dict, queues: dict, now: float) -> dict:
    """Sanitize a player without confusing a physical member with its queue."""
    media = raw.get("current_media") or {}
    queue_id = identity(media.get("source_id")) or identity(raw.get("active_source"))
    queue_id = queue_id if queue_id in queues else identity(raw.get("player_id"))
    queue = queues.get(queue_id, {})
    uri = media.get("uri", "")
    source = uri.partition("://")[0] if isinstance(uri, str) and "://" in uri else None
    source = (
        identity(source) if source not in {"library", "http", "https", "file"} else None
    )
    clean = {
        "id": identity(raw.get("player_id")),
        "provider": identity(raw.get("provider")),
        "source_provider": source,
        "source_domain": source,
        "queue_id": queue_id,
        "item_id": item_identity(media) or queue.get("item_id"),
        "state": raw.get("playback_state", raw.get("state")),
        "available": raw.get("available"),
        "enabled": raw.get("enabled"),
        "elapsed": raw.get("elapsed_time"),
        "duration": media.get("duration"),
        "updated_at": now,
        "members": [v for x in raw.get("group_members", []) if (v := identity(x))],
    }
    refresh_queue_sources({clean["id"]: clean}, queue)
    return clean


def failure_reason(error: object) -> str:
    """Classify known error evidence; ambiguous failures stay unknown."""
    text = str(error).lower()
    if any(
        word in text
        for word in (
            "authentication",
            "unauthorized",
            "forbidden",
            "invalid token",
        )
    ) or re.search(
        r"\b(?:http(?:/\d(?:\.\d)?)?|status(?:\s+code)?|response|error)\s*[:=]?\s*(?:401|403)\b",
        text,
    ):
        return "auth"
    if any(
        word in text for word in ("configuration", "invalid config", "not configured")
    ):
        return "configuration"
    if any(
        word in text
        for word in (
            "typeerror",
            "attributeerror",
            "keyerror",
            "already registered",
            "traceback",
            "wsmsgtype",
        )
    ):
        return "code"
    if any(
        word in text
        for word in (
            "timeout",
            "timed out",
            "connection",
            "network",
            "dns",
            "unreachable",
            "write error",
            "transport",
            "closed",
        )
    ):
        return "network"
    return "unknown"
