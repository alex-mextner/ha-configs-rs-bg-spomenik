# Copyright (C) 2026 alex-mextner
"""Recheck native identity before forwarding a coordinated phone action."""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any, Protocol

from ha_youtube_cast import DIGEST, MAX_POSITION, CastRequest, reject
from ha_youtube_cast_backend import (
    MAX_LEASE,
    MAX_VOLUME,
    adapter_url,
    digest,
    kodi_time,
    validate_request,
)

if TYPE_CHECKING:
    from collections.abc import Callable

READ_METHODS = frozenset(
    {
        "Player.GetActivePlayers",
        "Player.GetItem",
        "Player.GetProperties",
        "Application.GetProperties",
    }
)
CONTROL_METHODS = frozenset(
    {
        "Player.PlayPause",
        "Player.Seek",
        "Player.Stop",
        "Application.SetVolume",
        "Application.SetMute",
    }
)
TIME_FIELDS = frozenset({"hours", "minutes", "seconds", "milliseconds"})
MINUTES = 60
MILLISECONDS = 1000


class MediaCoordinator(Protocol):
    """Public bridge intent boundary, including its original native baseline."""

    def ready(self) -> bool:
        """Check installed capabilities without polling or waking media."""
        ...

    def claim(self, request: CastRequest, deadline: float) -> str:
        """Fence older preparation and record the native/power baseline."""
        ...

    def current(self, request: CastRequest, lease: str, deadline: float) -> bool:
        """Check the admitted request and current power intent."""
        ...

    def wake(self, request: CastRequest, lease: str, deadline: float) -> None:
        """Use the normal power path after its own immediate intent check."""
        ...

    def cancel(self, request: CastRequest, lease: str) -> None:
        """Fence this shared admission without stopping or changing native media."""
        ...

    def mutate(  # noqa: PLR0913 - explicit guarded action boundary
        self,
        request: CastRequest,
        lease: str,
        expected_file_sha256: str | None,
        method: str,
        params: dict[str, Any],
        *,
        deadline: float,
    ) -> Any:
        """Recheck intent and native baseline immediately before dispatch."""
        ...

    def settle(self, request: CastRequest, lease: str, deadline: float) -> str:
        """Retain independent exact-delivery authority for cancellation cleanup."""
        ...

    def ended(self, request: CastRequest, expected_file_sha256: str) -> bool:
        """Read a correlated natural-end event; absence is insufficient."""
        ...


def _deadline(value: float) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= time.monotonic()
    ):
        reject("request_deadline")


def _request(request: CastRequest) -> None:
    if not isinstance(request, CastRequest):
        reject("invalid_request")
    validate_request(request)


def _lease(value: str) -> None:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_LEASE:
        reject("invalid_intent_lease")


def _time(value: Any) -> bool:
    if not isinstance(value, dict) or set(value) != TIME_FIELDS:
        return False
    if any(type(part) is not int or part < 0 for part in value.values()):
        return False
    return (
        value["hours"] * 3600
        + value["minutes"] * 60
        + value["seconds"]
        + value["milliseconds"] / MILLISECONDS
        <= MAX_POSITION
        and value["minutes"] < MINUTES
        and value["seconds"] < MINUTES
        and value["milliseconds"] < MILLISECONDS
    )


def _player(params: dict[str, Any]) -> bool:
    return type(params.get("playerid")) is int and params["playerid"] == 1


def _control(method: str, params: dict[str, Any]) -> None:
    accepted = False
    if method == "Player.Stop":
        accepted = set(params) == {"playerid"} and _player(params)
    elif method == "Player.PlayPause":
        accepted = (
            set(params) == {"playerid", "play"}
            and _player(params)
            and type(params["play"]) is bool
        )
    elif method == "Player.Seek":
        value = params.get("value")
        accepted = (
            set(params) == {"playerid", "value"}
            and _player(params)
            and isinstance(value, dict)
            and set(value) == {"time"}
            and _time(value["time"])
        )
    elif method == "Application.SetVolume":
        volume = params.get("volume")
        accepted = (
            set(params) == {"volume"}
            and type(volume) is int
            and 0 <= volume <= MAX_VOLUME
        )
    elif method == "Application.SetMute":
        accepted = set(params) == {"mute"} and type(params["mute"]) is bool
    if not accepted:
        reject("invalid_control_rpc")


def _open(request: CastRequest, params: dict[str, Any]) -> None:
    expected = {
        "item": {"file": adapter_url(request.request_id)},
        "options": {"resume": kodi_time(request.start_seconds), "repeat": "off"},
    }
    options = params.get("options")
    resume = options.get("resume") if isinstance(options, dict) else None
    if params != expected or not _time(resume):
        reject("invalid_open_rpc")


class GuardedHostBinding:
    """Validate phone RPCs while the shared coordinator owns all actual actors."""

    def __init__(
        self,
        rpc: Callable[[str, dict[str, Any], float], Any],
        *,
        coordinator: MediaCoordinator | None = None,
        transport_errors: tuple[type[Exception], ...] = (),
    ) -> None:
        """Retain dependencies; construction performs no native operation."""
        self._read = rpc
        self.coordinator = coordinator
        self.transport_errors = transport_errors

    def ready(self) -> bool:
        """Fail closed until the concrete shared coordinator is installed."""
        return self.coordinator is not None and self.coordinator.ready() is True

    def _coordinator(self) -> MediaCoordinator:
        coordinator = self.coordinator
        if coordinator is None or coordinator.ready() is not True:
            reject("backend_not_ready")
        return coordinator

    def _current(
        self, request: CastRequest, lease: str, deadline: float
    ) -> MediaCoordinator:
        _request(request)
        _lease(lease)
        _deadline(deadline)
        coordinator = self._coordinator()
        if coordinator.current(request, lease, deadline) is not True:
            reject("intent_changed")
        return coordinator

    def claim(self, request: CastRequest, deadline: float) -> str:
        """Admit only a validated request through the real shared intent seam."""
        _request(request)
        _deadline(deadline)
        lease = self._coordinator().claim(request, deadline)
        _lease(lease)
        return lease

    def current(self, request: CastRequest, lease: str, deadline: float) -> bool:
        """Read the shared intent without taking or changing ownership."""
        _request(request)
        _lease(lease)
        _deadline(deadline)
        return self._coordinator().current(request, lease, deadline) is True

    def wake(self, request: CastRequest, lease: str, deadline: float) -> None:
        """Forward startup only for the still-current explicit request."""
        self._current(request, lease, deadline).wake(request, lease, deadline)

    def cancel(self, request: CastRequest, lease: str) -> None:
        """Revoke only this lease; cancellation has no native actor permission."""
        _request(request)
        _lease(lease)
        self._coordinator().cancel(request, lease)

    def rpc(self, method: str, params: dict[str, Any], deadline: float) -> Any:
        """Expose a bounded read channel that cannot dispatch player actions."""
        _deadline(deadline)
        if method not in READ_METHODS or not isinstance(params, dict):
            reject("invalid_read_rpc")
        try:
            return self._read(method, params, deadline)
        except self.transport_errors as error:
            if str(error) != "rpc_unavailable":
                raise
            message = "native_rpc_unavailable"
            raise OSError(message) from error

    def _native_matches(self, expected: str, deadline: float) -> None:
        players = self.rpc("Player.GetActivePlayers", {}, deadline)
        if not isinstance(players, list) or len(players) != 1:
            reject("native_owner_changed")
        video = players[0]
        if (
            not isinstance(video, dict)
            or not _player(video)
            or video.get("type") != "video"
            or video.get("playertype") != "internal"
        ):
            reject("native_owner_changed")
        result = self.rpc(
            "Player.GetItem", {"playerid": 1, "properties": ["file"]}, deadline
        )
        item = result.get("item") if isinstance(result, dict) else None
        file = item.get("file") if isinstance(item, dict) else None
        if not isinstance(file, str) or digest(file) != expected:
            reject("native_owner_changed")

    def mutate(  # noqa: PLR0913 - explicit guarded action boundary
        self,
        request: CastRequest,
        lease: str,
        expected_file_sha256: str | None,
        method: str,
        params: dict[str, Any],
        *,
        deadline: float,
    ) -> Any:
        """Check native identity then shared intent immediately before dispatch."""
        coordinator = self._current(request, lease, deadline)
        if not isinstance(params, dict):
            reject("invalid_control_rpc")
        if method == "Player.Open" and expected_file_sha256 is None:
            _open(request, params)
        elif (
            method in CONTROL_METHODS
            and isinstance(expected_file_sha256, str)
            and DIGEST.fullmatch(expected_file_sha256)
        ):
            _control(method, params)
            self._native_matches(expected_file_sha256, deadline)
        else:
            reject("invalid_control_rpc")
        self._current(request, lease, deadline)
        return coordinator.mutate(
            request, lease, expected_file_sha256, method, params, deadline=deadline
        )

    def settle(self, request: CastRequest, lease: str, deadline: float) -> str:
        """Validate cleanup identity without requiring a superseded Open admission."""
        _request(request)
        _lease(lease)
        _deadline(deadline)
        return self._coordinator().settle(request, lease, deadline)

    def ended(self, request: CastRequest, expected_file_sha256: str) -> bool:
        """Read only correlated end evidence from the shared coordinator."""
        _request(request)
        if not isinstance(expected_file_sha256, str) or not DIGEST.fullmatch(
            expected_file_sha256
        ):
            reject("invalid_native_identity")
        return self._coordinator().ended(request, expected_file_sha256) is True
