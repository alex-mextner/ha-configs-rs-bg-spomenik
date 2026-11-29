# Copyright (c) 2026 Alex Ultra
"""Guarded native text speech through the existing announcement controller."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from typing import TYPE_CHECKING

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.core import SupportsResponse, callback
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .providers import (
    ProviderNotReadyError,
    native_text_command,
    validate_native_response,
)
from .text_policy import may_announce

if TYPE_CHECKING:
    from homeassistant.auth.models import User
    from homeassistant.core import Event, EventStateChangedData, ServiceCall

    from . import Manager

_LOGGER = logging.getLogger(__name__)
TEXT_BUDGET = 20.0
ROOM_SCHEMA = {
    cv.slug: vol.Schema(
        {
            vol.Required("speaker"): cv.entity_id,
            vol.Required("playback_entities"): cv.entity_ids,
            vol.Required("enabled_entity"): cv.entity_id,
            vol.Optional("start", default="08:00:00"): cv.time,
            vol.Optional("end", default="22:00:00"): cv.time,
        }
    )
}


class TextCompletion:
    """Observe a fresh start/end pair only after this native dispatch is admitted."""

    def __init__(self) -> None:
        """Keep completion evidence independent of preparatory volume echoes."""
        self.admitted: float | None = None
        self.started = asyncio.Event()
        self.ended = asyncio.Event()

    def arm(self) -> None:
        """Start the evidence window immediately before the native service call."""
        self.started.clear()
        self.ended.clear()
        self.admitted = time.time()

    @callback
    def observe(self, event: Event[EventStateChangedData]) -> None:
        """Ignore earlier utterances without losing a fast pre-ACK completion."""
        state = event.data.get("new_state")
        if (
            self.admitted is None
            or state is None
            or state.last_updated_timestamp < self.admitted
        ):
            return
        alice = state.attributes.get("alice_state")
        if alice in ("SPEAKING", "NONE"):
            self.started.set()
        elif alice == "IDLE" and self.started.is_set():
            self.ended.set()

    async def wait(self, *, deadline: float) -> None:
        """Retain admitted speech ownership inside the existing work deadline."""
        if self.admitted is not None:
            with suppress(TimeoutError):
                async with asyncio.timeout_at(deadline):
                    await self.ended.wait()

    async def wait_after_error(self, error: Exception, *, deadline: float) -> None:
        """Release rejected dispatch unless fresh speech already owns the speaker."""
        if (
            isinstance(error, (ServiceValidationError, Unauthorized))
            and not self.started.is_set()
        ):
            return
        # Other failures may be a lost ACK, with a delayed speech-start report.
        await self.wait(deadline=deadline)


class RoomAnnouncements:
    """Keep speech local to an explicitly configured room and current incident."""

    def __init__(self, manager: Manager) -> None:
        """Share the controller's lock, native transport and recovery ownership."""
        self.manager = manager
        self.hass = manager.hass

    def register(self) -> None:
        """Expose a bounded text action; room configuration selects the speaker."""
        self.hass.services.async_register(
            "remote_announcements",
            "announce_text",
            self.announce,
            schema=vol.Schema(
                {
                    vol.Required("room"): cv.slug,
                    vol.Required("message"): vol.All(
                        cv.string,
                        vol.Length(min=1, max=240),
                        vol.Match(r"^[^<>\x00-\x1f]+$"),
                    ),
                    vol.Required("condition_entity"): cv.entity_id,
                    vol.Required("condition_last_changed"): cv.string,
                    vol.Optional("condition_state", default="on"): vol.In(
                        ("on", "off")
                    ),
                }
            ),
            supports_response=SupportsResponse.OPTIONAL,
        )

    def in_room(self, entity: str, room: str) -> bool:
        """Require the native speaker's actual HA area; never choose another room."""
        entry = entity_registry.async_get(self.hass).async_get(entity)
        if entry is None or entry.platform != "yandex_station":
            return False
        device = (
            device_registry.async_get(self.hass).async_get(entry.device_id)
            if entry.device_id
            else None
        )
        return (entry.area_id or (device.area_id if device else None)) == room

    def allowed(self, call: ServiceCall, room: dict) -> bool:
        """Do not speak stale incidents, disabled alerts or quiet-hour requests."""
        current = self.hass.states.get(call.data["condition_entity"])
        enabled = self.hass.states.get(room["enabled_entity"])
        return (
            current is not None
            and current.last_changed.isoformat() == call.data["condition_last_changed"]
            and not self.manager.closing
            and may_announce(
                current=current.state if current else None,
                expected=call.data["condition_state"],
                enabled=enabled.state if enabled else "unknown",
                now=dt_util.now().time(),
                window=(room["start"], room["end"]),
            )
        )

    def _authorize_room(self, user: User, call: ServiceCall, room: dict) -> None:
        """Authorize the configured speaker and announcement conditions."""
        for target, permission in (
            (room["speaker"], POLICY_CONTROL),
            (room["speaker"], POLICY_READ),
            (call.data["condition_entity"], POLICY_READ),
            (room["enabled_entity"], POLICY_READ),
        ):
            if not user.permissions.check_entity(target, permission):
                raise Unauthorized(
                    context=call.context, entity_id=target, permission=permission
                )

    def _authorize_playback(self, user: User, call: ServiceCall, room: dict) -> None:
        """Authorize media states that influence the audible volume."""
        for entity in room["playback_entities"]:
            if not user.permissions.check_entity(entity, POLICY_READ):
                raise Unauthorized(
                    context=call.context, entity_id=entity, permission=POLICY_READ
                )
            state = self.hass.states.get(entity)
            if state is None:
                continue
            # Match Manager.entity_has_media: an explicit empty primary owner
            # suppresses the paired fallback, so that fallback state is not read.
            owner = state.attributes.get(
                "media_control_entity_id",
                state.attributes.get("paired_player_entity_id"),
            )
            if owner and not user.permissions.check_entity(owner, POLICY_READ):
                raise Unauthorized(
                    context=call.context, entity_id=owner, permission=POLICY_READ
                )

    async def announce(self, call: ServiceCall) -> dict[str, str]:
        """Serialize with labels/cues and preserve all guarded volume recovery."""
        user = None
        if call.context.user_id:
            user = await self.hass.auth.async_get_user(call.context.user_id)
            if user is None:
                raise UnknownUser(context=call.context)
        room_id = call.data["room"]
        room = self.manager.config.get("rooms", {}).get(room_id)
        if room is None:
            if user is not None and not user.is_admin:
                raise Unauthorized(context=call.context)
            return {"status": "skipped", "reason": "room_not_configured"}
        entity = room["speaker"]
        if user is not None and not user.is_admin:
            self._authorize_room(user, call, room)
        async with self.manager.playback_lock:
            if user is not None and not user.is_admin:
                self._authorize_playback(user, call, room)
            if not self.allowed(call, room) or not self.in_room(entity, room_id):
                return {"status": "skipped", "reason": "condition_or_room_changed"}
            try:
                return await self._speak(call, room)
            except Unauthorized:
                raise
            except (HomeAssistantError, ProviderNotReadyError, TimeoutError) as error:
                reason = self.manager.failure_reason(error)
                _LOGGER.info("Room announcement not delivered: %s", reason)
                return {"status": "not_delivered", "reason": reason}

    async def _speak(self, call: ServiceCall, room: dict) -> dict[str, str]:
        """Send one native phrase and wait for speech completion within one bound."""
        manager = self.manager
        entity = room["speaker"]
        before = self.hass.states.get(entity)
        if (
            before is None
            or before.state in ("unknown", "unavailable")
            or before.attributes.get("restored")
            or before.attributes.get("assumed_state")
        ):
            return {"status": "not_delivered", "reason": "speaker_unavailable"}
        if before.attributes.get("alice_state") != "IDLE":
            return {"status": "skipped", "reason": "speaker_busy_or_unconfirmed"}
        # The shared helper retires expired readback ownership on a fresh request.
        manager.check_aisis_volume_recovery(before)
        if (
            manager.services.pending
            or entity in manager.volume_recovery
            or entity in manager.late_initials
            or entity in manager.pending_remutes
        ):
            return {"status": "skipped", "reason": "speaker_recovery_pending"}
        if (
            not self.hass.services.has_service("yandex_station", "send_command")
            or self.hass.services.supports_response("yandex_station", "send_command")
            is SupportsResponse.NONE
        ):
            message = "native_service_unavailable"
            raise ProviderNotReadyError(message)
        playback = manager.playback(
            "yandex",
            entity,
            playback_entities=room["playback_entities"],
            budget=TEXT_BUDGET,
            native_music=True,
        )
        completion = TextCompletion()

        @callback
        def observe(event: Event[EventStateChangedData]) -> None:
            # Volume ownership remains active before and after speech admission.
            playback.observe(event)
            completion.observe(event)

        unsubscribe = async_track_state_change_event(self.hass, [entity], observe)
        manager.active_label = playback

        def may_speak() -> bool:
            return (
                self.allowed(call, room)
                and self.in_room(entity, call.data["room"])
                and entity not in manager.volume_recovery
                and not playback.initial_preempted
                and manager.at_label_volume(playback)
            )

        def admit_speech() -> bool:
            state = self.hass.states.get(entity)
            if (
                not may_speak()
                or state is None
                or state.attributes.get("alice_state") != "IDLE"
            ):
                return False
            # Arm inside ServiceCalls immediately before native dispatch. An old
            # utterance cannot complete this one, and a fast new utterance may
            # legitimately start and end before the command ACK arrives.
            completion.arm()
            return True

        try:
            await manager.prepare_playback(playback)
            if not may_speak():
                return {"status": "skipped", "reason": "condition_changed"}
            try:
                sent = await manager.services.call(
                    ("yandex_station", "send_command"),
                    {"entity_id": entity, **native_text_command(call.data["message"])},
                    deadline=playback.work_deadline,
                    guard=admit_speech,
                    response_validator=validate_native_response,
                )
            except (HomeAssistantError, ProviderNotReadyError, TimeoutError) as error:
                await completion.wait_after_error(
                    error, deadline=playback.work_deadline
                )
                raise
            if not sent:
                return {"status": "skipped", "reason": "condition_changed"}
            await completion.wait(deadline=playback.work_deadline)
            return {
                "status": "completed"
                if completion.ended.is_set()
                else "sent_unconfirmed"
            }
        finally:
            unsubscribe()
            try:
                await manager.restore_playback(playback, report_status=False)
            finally:
                manager.active_label = None
                state = self.hass.states.get(entity)
                if state is not None:
                    manager.reconcile_initial(state)
