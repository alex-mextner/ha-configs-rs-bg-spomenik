"""Read the existing local HA power intent before projector playback actions."""

from __future__ import annotations

import json
import os
import shlex
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self

MAX_STATE_BYTES = 65536
MAX_REVISION_LENGTH = 128
STATE_UNAVAILABLE = "power_state_unavailable"
REVISION_REQUIRED = "power_intent_revision_required"
INTENT_CHANGED = "power_intent_changed"
PROJECTOR_NOT_READY = "projector_not_ready"
StateReader = Callable[[str], dict[str, Any]]


class PowerGuardError(RuntimeError):
    """A fixed public error code, with no credential or HTTP body details."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        """Decline every redirect, preserving the loopback credential boundary."""
        return


def _token(env_file: Path) -> str:
    value = os.environ.get("HA_TOKEN", "").strip()
    if value:
        return value
    try:
        for line in env_file.read_text().splitlines():
            key, separator, raw = line.strip().removeprefix("export ").partition("=")
            if separator and key.strip() == "HA_TOKEN":
                values = shlex.split(raw, comments=True)
                if len(values) == 1 and values[0]:
                    return values[0]
    except (OSError, ValueError):
        pass
    raise PowerGuardError(STATE_UNAVAILABLE)


def _decode_state(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_STATE_BYTES:
        raise PowerGuardError(STATE_UNAVAILABLE)
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise PowerGuardError(STATE_UNAVAILABLE) from None
    if not isinstance(value, dict):
        raise PowerGuardError(STATE_UNAVAILABLE)
    return value


def _read_response(request: urllib.request.Request) -> dict[str, Any]:
    """Read one bounded loopback response without forwarding credentials."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=2) as response:
            raw = response.read(MAX_STATE_BYTES + 1)
    except (OSError, ValueError, urllib.error.URLError):
        raise PowerGuardError(STATE_UNAVAILABLE) from None
    return _decode_state(raw)


def read_state(entity_id: str, *, env_file: Path | None = None) -> dict[str, Any]:
    """Retain the explicit state-reader interface for isolated callers."""
    if entity_id not in {
        "media_player.projector",
        "binary_sensor.projector_hdmi_connected",
    }:
        raise PowerGuardError(STATE_UNAVAILABLE)
    token = _token(env_file or Path.home() / ".env")
    request = urllib.request.Request(
        "http://127.0.0.1:8123/api/states/" + entity_id,
        headers={"Authorization": "Bearer " + token},
    )
    return _read_response(request)


def read_power_readiness(
    expected_revision: str | None = None, *, env_file: Path | None = None
) -> dict[str, Any]:
    """Obtain live native freshness; never fall back to cached REST states."""
    data = {"entity_id": "media_player.projector"}
    if expected_revision is not None:
        data["expected_revision"] = _revision(expected_revision)
    request = urllib.request.Request(
        "http://127.0.0.1:8123/api/services/"
        "ekf_appliances/read_power_readiness?return_response",
        data=json.dumps(data).encode(),
        headers={
            "Authorization": "Bearer " + _token(env_file or Path.home() / ".env"),
            "Content-Type": "application/json",
        },
        method="POST",
    )
    response = _read_response(request).get("service_response")
    if not isinstance(response, dict) or set(response) != {"media_player.projector"}:
        raise PowerGuardError(STATE_UNAVAILABLE)
    snapshot = response["media_player.projector"]
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("source") != "ekf_appliances.projector"
        or type(snapshot.get("version")) is not int
        or snapshot["version"] != 1
        or type(snapshot.get("ready")) is not bool
        or not isinstance(snapshot.get("revision"), str)
    ):
        raise PowerGuardError(STATE_UNAVAILABLE)
    try:
        _revision(snapshot["revision"])
    except PowerGuardError:
        raise PowerGuardError(STATE_UNAVAILABLE) from None
    return snapshot


def _revision(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise PowerGuardError(REVISION_REQUIRED)
    revision = str(value).strip()
    if (
        not revision
        or len(revision) > MAX_REVISION_LENGTH
        or revision.lower() in {"unknown", "unavailable", "none", "nan", "inf", "-inf"}
    ):
        raise PowerGuardError(REVISION_REQUIRED)
    return revision


class ProjectorPowerGuard:
    """Check that the projector still follows the intent that selected a file."""

    def __init__(
        self, expected_revision: object, *, state_reader: StateReader | None = None
    ) -> None:
        """Bind one intent to native freshness or an explicit test reader."""
        self.expected_revision = _revision(expected_revision)
        self.read_state = state_reader

    @classmethod
    def current(cls, *, state_reader: StateReader | None = None) -> Self:
        """Capture the current native revision for a legacy manual handoff."""
        if state_reader is None:
            revision = read_power_readiness()["revision"]
        else:
            projector = state_reader("media_player.projector")
            attributes = projector.get("attributes") or {}
            if not isinstance(attributes, dict):
                raise PowerGuardError(STATE_UNAVAILABLE)
            revision = attributes.get("power_intent_revision")
        guard = cls(revision, state_reader=state_reader)
        guard.check()
        return guard

    def check(self) -> None:
        """Reject changed, unknown, failed or off power states before playback."""
        if self.read_state is None:
            snapshot = read_power_readiness(self.expected_revision)
            if snapshot["revision"] != self.expected_revision:
                raise PowerGuardError(INTENT_CHANGED)
            if not snapshot["ready"]:
                raise PowerGuardError(PROJECTOR_NOT_READY)
            return
        hdmi = self.read_state("binary_sensor.projector_hdmi_connected")
        # Intent must be the final observation before the guarded action.
        projector = self.read_state("media_player.projector")
        attributes = projector.get("attributes") or {}
        if not isinstance(attributes, dict):
            raise PowerGuardError(STATE_UNAVAILABLE)
        if _revision(attributes.get("power_intent_revision")) != self.expected_revision:
            raise PowerGuardError(INTENT_CHANGED)
        if (
            projector.get("state") in {None, "off", "unknown", "unavailable"}
            or hdmi.get("state") != "on"
            or attributes.get("last_power_intent") is not True
            or attributes.get("power_sync_target") is not None
            or attributes.get("power_sync_error") is not None
        ):
            raise PowerGuardError(PROJECTOR_NOT_READY)
