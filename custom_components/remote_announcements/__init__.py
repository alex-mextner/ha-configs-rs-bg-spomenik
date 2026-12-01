# Copyright (c) 2026 Alex Ultra
"""Cached Bracho announcements for the confirmed universal-remote target."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from aiohttp import web
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.tts import async_get_media_source_audio
from homeassistant.components.tts.media_source import generate_media_source_id
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import SupportsResponse, callback, valid_entity_id
from homeassistant.exceptions import Unauthorized, UnknownUser
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry, discovery, entity_registry
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_state_change_event

from .audio import brisk_opus
from .core import (
    DEFAULT_TEMPO,
    PHRASES,
    VOICE_ID,
    ClipCache,
    LatestAnnouncement,
    TargetGate,
    can_restore_volume,
    can_resume,
    exception_info,
    speech_volume,
)
from .providers import (
    ProviderNotReadyError,
    dialogs_command,
    dialogs_tag,
    load_settings,
    prepare_dialogs,
    validate_native_response,
)
from .rejection import CUE_BUDGET, RejectionQueue, play_rejection
from .service_calls import ServiceCalls, ServiceTimeoutError
from .text import ROOM_SCHEMA, RoomAnnouncements

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import (
        Event,
        EventStateChangedData,
        HomeAssistant,
        ServiceCall,
        State,
    )
    from homeassistant.helpers.typing import ConfigType

    from .core import Clip

DOMAIN = "remote_announcements"
ATTEMPT_BUDGET = 2.0
RECOVERY_RESERVE = 0.6
REMUTE_GRACE = 2.0
COMPLETION_MARGIN = 0.2
AISIS_MINIMUM_VOLUME = 0.0
_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional(DOMAIN): vol.Schema(
            {
                vol.Required("target_entity"): cv.entity_id,
                vol.Required("backend_entity"): cv.entity_id,
                vol.Required("yandex_entity"): cv.entity_id,
                vol.Required("aisis_entity"): cv.entity_id,
                vol.Required("aisis_connected_entity"): cv.entity_id,
                vol.Required("area"): cv.string,
                vol.Optional("tts_entity", default="tts.bracho_bracho"): cv.entity_id,
                vol.Optional("playback_entities"): cv.entity_ids,
                vol.Optional("rooms", default={}): ROOM_SCHEMA,
                vol.Optional("volume_floor", default=0.5): vol.All(
                    vol.Coerce(float), vol.Range(min=0, max=1)
                ),
                vol.Optional("tempo", default=DEFAULT_TEMPO): vol.All(
                    vol.Coerce(float), vol.Range(min=1, max=1.6)
                ),
                vol.Optional("music_mode", default="native"): vol.In(
                    ("native", "pause")
                ),
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the cache, readiness sensor and effective-target listener."""
    if DOMAIN not in config:
        return True
    manager = Manager(hass, config[DOMAIN])
    hass.data[DOMAIN] = manager
    hass.http.register_view(ClipView(manager))
    hass.http.register_view(ManifestView(manager))
    await discovery.async_load_platform(hass, "sensor", DOMAIN, {}, config)

    async def prepare_service(_call: ServiceCall) -> None:
        """Prepare missing clips and provider mappings without speaker playback."""
        await manager.prepare()

    hass.services.async_register(DOMAIN, "prepare", prepare_service)

    async def reject_service(call: ServiceCall) -> dict[str, str]:
        """Queue one quiet cue for a rejected logical command."""
        return manager.rejections.submit(
            call.data["reason"], call.data.get("press_id") or call.context.id
        )

    hass.services.async_register(
        DOMAIN,
        "reject",
        reject_service,
        schema=vol.Schema(
            {
                vol.Required("reason"): vol.All(cv.string, vol.Length(min=1, max=128)),
                vol.Optional("press_id"): vol.All(cv.string, vol.Length(max=256)),
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )

    manager.register_volume_service()
    RoomAnnouncements(manager).register()

    async def start(_event: Event | None = None) -> None:
        """Seed the initial target before enabling change announcements."""
        manager.gate.changed(manager.current_target())
        manager.unsubscribe = async_track_state_change_event(
            hass, [manager.config["target_entity"]], manager.target_changed
        )
        await manager.prepare()

    async def stop(_event: Event) -> None:
        """Stop new announcements and bound pending provider shutdown."""
        await manager.close()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)
    if hass.is_running:
        hass.async_create_task(start())
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, start)
    return True


@dataclass(frozen=True)
class VolumeRestore:
    """Describe the remembered level and the transient level until readback."""

    original: float
    applied: float
    expect_mute: bool = False
    admitted: float = field(default_factory=time.time, compare=False, repr=False)


@dataclass(frozen=True)
class ManualVolume:
    """Fence automatic playback until a human level is observed."""

    selected: float
    previous_levels: frozenset[float]
    before: State | None
    pending_mute_levels: frozenset[float] = frozenset()
    cleanup_deadline: float = field(
        default_factory=lambda: time.monotonic() + ATTEMPT_BUDGET + REMUTE_GRACE,
        compare=False,
        repr=False,
    )
    admitted: float = field(default_factory=time.time, compare=False, repr=False)

    def confirmed(self, state: State, previous: State | None) -> bool:
        """Ignore cached, unrelated and older write echoes."""
        if state.last_updated_timestamp < self.admitted or not reliable_volume(state):
            return False
        level = state.attributes["volume_level"]
        previous = previous or self.before
        if (
            previous
            and reliable_volume(previous)
            and (
                can_restore_volume(
                    level, previous.attributes["volume_level"], muted=False
                )
                and state.attributes.get("is_volume_muted")
                == previous.attributes.get("is_volume_muted")
            )
        ):
            return False
        muted = state.attributes.get("is_volume_muted") is True
        if muted and any(
            can_restore_volume(level, stale, muted=False)
            for stale in self.pending_mute_levels
        ):
            return False
        # A positive write cannot cause a fresh mute. An older admitted mute
        # with this remembered level was excluded above.
        if (
            muted
            and previous
            and reliable_volume(previous)
            and not previous.attributes.get("is_volume_muted")
        ):
            return True
        if can_restore_volume(level, self.selected, muted=False):
            return not muted
        return not any(
            can_restore_volume(level, stale, muted=False)
            for stale in self.previous_levels
        )


def reliable_volume(state: State) -> bool:
    """Check for actual local level feedback before retiring ownership."""
    volume = state.attributes.get("volume_level")
    return (
        state.state not in ("unknown", "unavailable")
        and not state.attributes.get("assumed_state")
        and not state.attributes.get("restored")
        and type(volume) in (float, int)
        and 0 <= volume <= 1
    )


class SpeechPlayback:
    """State observed during one announcement, including temporary volume changes."""

    def __init__(
        self,
        before: State,
        applied: float,
        *,
        pause: bool,
        verify_volume: bool,
        budget: float | None = None,
    ) -> None:
        """Snapshot original music and volume with one controller deadline."""
        self.entity = before.entity_id
        self.old_volume = before.attributes.get("volume_level")
        self.muted_before = bool(before.attributes.get("is_volume_muted"))
        self.old_content = before.attributes.get("media_content_id")
        self.applied, self.pause = applied, pause
        self.verify_volume = verify_volume
        self.paused, self.raised = False, False
        self.started = time.monotonic()
        self.budget = ATTEMPT_BUDGET if budget is None else budget
        self.recovery_deadline = self.started + self.budget
        self.cleanup_deadline = self.recovery_deadline + REMUTE_GRACE
        self.initial_deadline = self.cleanup_deadline
        self.initial_admitted: float | None = None
        self.initial_preempted = False
        self.initial_feedback = asyncio.Event()
        self.work_deadline = self.recovery_deadline - RECOVERY_RESERVE
        self.remute_lock = asyncio.Lock()
        self.recovery_failed = False
        self.recovery_reason: str | None = None
        self.speaking, self.ended = asyncio.Event(), asyncio.Event()
        self.override_observed, self.user_changed_volume = False, False

    def relinquish_volume(self, earlier_levels: set[float] | None = None) -> None:
        """Yield to the digit and retain any earlier admitted write in its fence."""
        if earlier_levels is not None and self.raised:
            earlier_levels.add(self.applied)
        self.user_changed_volume = True
        self.initial_preempted = False
        self.initial_feedback.set()

    def at_baseline(self, state: State) -> bool:
        """Compare the actual level and mute with the original snapshot."""
        return (
            reliable_volume(state)
            and can_restore_volume(
                state.attributes["volume_level"], self.old_volume, muted=False
            )
            and bool(state.attributes.get("is_volume_muted")) == self.muted_before
        )

    def owns_level(self, state: State) -> bool:
        """Match the audible initial write for this baseline."""
        return reliable_volume(state) and can_restore_volume(
            state.attributes["volume_level"],
            self.applied,
            muted=bool(state.attributes.get("is_volume_muted")),
        )

    @callback
    def observe(self, event: Event[EventStateChangedData]) -> None:
        """Observe speech completion and later human volume changes."""
        state = event.data.get("new_state")
        if state is None:
            return
        if (
            self.initial_admitted is not None
            and reliable_volume(state)
            and state.last_updated_timestamp >= self.initial_admitted
        ):
            if not self.at_baseline(state) and not self.owns_level(state):
                if not self.override_observed and not self.user_changed_volume:
                    # A queued human choice can arrive before our initial write.
                    # Preserve the latest observable choice if our write follows.
                    self.old_volume = state.attributes["volume_level"]
                    self.muted_before = bool(state.attributes.get("is_volume_muted"))
                    self.initial_preempted = True
                else:
                    self.user_changed_volume = True
            if (
                self.initial_preempted
                or self.user_changed_volume
                or self.owns_level(state)
            ):
                self.initial_feedback.set()
        if (
            self.raised
            and reliable_volume(state)
            and (
                self.initial_admitted is None
                or state.last_updated_timestamp >= self.initial_admitted
            )
        ):
            at_override = can_restore_volume(
                state.attributes.get("volume_level"),
                self.applied,
                muted=state.attributes.get("is_volume_muted", False),
            )
            if at_override:
                self.override_observed = True
            elif (
                self.override_observed
                and reliable_volume(state)
                and not self.owns_level(state)
            ):
                self.user_changed_volume = True
        alice = state.attributes.get("alice_state")
        if alice in ("SPEAKING", "NONE"):
            self.speaking.set()
        elif self.speaking.is_set() and alice == "IDLE":
            self.ended.set()

    def completion_wait(self, normal: float) -> float:
        """Keep completion waits inside the budget reserved for speech."""
        return max(0.0, min(normal, self.work_deadline - time.monotonic()))


class Manager:
    """Coordinate cached speech, speaker choice and bounded playback recovery."""

    def __init__(self, hass: HomeAssistant, config: ConfigType) -> None:
        """Own provider state, prepared clips and serialized announcement work."""
        self.hass, self.config = hass, config
        self.folder = Path(hass.config.path(".tts", DOMAIN))
        self.settings_path = self.folder / "providers.json"
        self.cache = ClipCache(self.folder, VOICE_ID, config["tempo"])
        self.settings = {}
        self.gate = TargetGate()
        self.queue = LatestAnnouncement(self.announce, on_error=self.failed)
        self.playback_lock = asyncio.Lock()
        self.rejections = RejectionQueue(
            lambda item: play_rejection(self, item, SpeechPlayback),
            report=self.feedback_status,
        )
        self.prepare_lock = asyncio.Lock()
        self.status = "starting"
        self.public_status = {
            "voice": "Брачо",
            "physical_latency_verified": False,
            "supports_label_volume_adoption": True,
        }
        self.listeners = set()
        self.unsubscribe = None
        self.generation = 0
        self.closing = False
        self.services = ServiceCalls(hass)
        self.volume_recovery: dict[str, VolumeRestore | ManualVolume] = {}
        self.late_initials: dict[str, SpeechPlayback] = {}
        self.active_label: SpeechPlayback | None = None
        self.selection_lock = asyncio.Lock()
        self.manual_writes: set[asyncio.Task] = set()
        self.selecting_volume: set[str] = set()
        self.unsubscribe_volume = async_track_state_change_event(
            hass,
            [config["aisis_entity"], *self.yandex_entities],
            self.observe_recovery,
        )
        self.volume_waiters: set[asyncio.Event] = set()
        self.pending_remutes: dict[str, tuple[SpeechPlayback, asyncio.Task[None]]] = {}

    @property
    def yandex_entities(self) -> set[str]:
        """Include configured room speakers in native volume recovery."""
        return {
            self.config["yandex_entity"],
            *(room["speaker"] for room in self.config.get("rooms", {}).values()),
        }

    async def close(self) -> None:
        """Stop target listening while retaining unfinished provider ownership."""
        self.closing = True
        self.late_initials.clear()
        if self.active_label:
            self.active_label.initial_feedback.set()
        if self.unsubscribe_volume:
            self.unsubscribe_volume()
            self.unsubscribe_volume = None
        for task in self.manual_writes:
            task.cancel()
        for waiter in self.volume_waiters:
            waiter.set()
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None
        await asyncio.gather(
            self.queue.stop(grace_seconds=ATTEMPT_BUDGET),
            self.rejections.stop(grace_seconds=CUE_BUDGET),
        )
        tasks = [task for _, task in self.pending_remutes.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            self.pending_remutes.clear()
        await self.services.close(0.05)

    @callback
    def update(self, status: str, **values: Any) -> None:
        """Publish nonsecret status and notify the readiness sensor."""
        self.status = status
        self.public_status.update(values)
        for listener in self.listeners:
            listener()

    @callback
    def feedback_status(self, status: str, values: dict[str, Any]) -> None:
        """Publish cue outcomes without changing spoken-label readiness."""
        self.update(
            self.status,
            rejection_status=status,
            **{f"rejection_{key}": value for key, value in values.items()},
        )

    @staticmethod
    def failure_reason(error: Exception) -> str:
        """Expose only fixed provider reasons or a sanitized exception type."""
        return (
            str(error)
            if isinstance(error, ProviderNotReadyError)
            else type(error).__name__
        )

    @callback
    def failed(self, error: Exception) -> None:
        """Report fixed provider reasons or a sanitized exception type."""
        reason = self.failure_reason(error)
        self.update(
            reason if isinstance(error, ProviderNotReadyError) else "error",
            reason=reason,
        )
        _LOGGER.info("Announcement not delivered: %s", reason)

    def current_target(self) -> str:
        """Read the current effective route from Home Assistant."""
        state = self.hass.states.get(self.config["target_entity"])
        return state.state if state else "unknown"

    @staticmethod
    def lease_ended(old: State | None, state: State) -> bool:
        """Recognize an initialized manual-to-automatic control transition."""
        return bool(
            old
            and old.state in PHRASES
            and state.state in PHRASES
            and state.state != "speaker"
            and old.attributes.get("initialized") is True
            and state.attributes.get("initialized") is True
            and old.attributes.get("lease_until")
            and state.attributes.get("lease_until") is None
        )

    @callback
    def target_changed(self, event: Event[EventStateChangedData]) -> None:
        """Queue confirmed route changes or lease exits; invalidate older attempts."""
        state = event.data.get("new_state")
        old = event.data.get("old_state")
        if self.closing or state is None:
            return
        lease_ended = self.lease_ended(old, state)
        if old is None or state.state != old.state or lease_ended:
            self.generation += 1
        if (
            old is None
            or state.attributes.get("initialized") is False
            or old.attributes.get("initialized") is False
        ):
            self.gate.changed(state.state)
            return
        if self.gate.changed(state.state) or lease_ended:
            self.queue.submit(state.state)

    async def prepare(self) -> None:
        """Generate missing clips once and prepare configured providers."""
        async with self.prepare_lock:
            self.update("preparing")
            try:

                async def generate(text: str) -> tuple[bytes, float]:
                    """Synthesize one fixed label and encode its brisk cached clip."""
                    source = generate_media_source_id(
                        self.hass,
                        text,
                        engine=self.config["tts_entity"],
                        language="ru",
                        cache=True,
                        options={
                            "voice_id": VOICE_ID,
                            "backend": "s2.1-pro-free",
                            "latency": "balanced",
                        },
                    )
                    _, audio = await async_get_media_source_audio(self.hass, source)
                    return await brisk_opus(audio, self.config["tempo"])

                await self.cache.prepare(generate)
                self.settings = await self.hass.async_add_executor_job(
                    load_settings, self.settings_path
                )
                yandex_status = "needs_dialogs_credentials"
                try:
                    try:
                        for clip in self.cache.clips.values():
                            dialogs_tag(self.settings, clip.key)
                    except ProviderNotReadyError:
                        if not self.settings.get("dialogs", {}).get("oauth_token"):
                            message = "needs_dialogs_credentials"
                            raise ProviderNotReadyError(message) from None
                        self.settings = await prepare_dialogs(
                            async_get_clientsession(self.hass),
                            self.settings_path,
                            self.cache.clips,
                            self.settings,
                        )
                    yandex_status = "ready"
                except ProviderNotReadyError as error:
                    yandex_status = str(error)
                self.update(
                    "prepared",
                    clips_ready=len(self.cache.clips),
                    duration_seconds={
                        key: round(clip.duration, 3)
                        for key, clip in self.cache.clips.items()
                    },
                    yandex_status=yandex_status,
                    aisis_status="ready"
                    if self.aisis_ready()
                    else "needs_aisis_cache_install",
                )
                backend, _ = self.speaker()
                self.update(
                    yandex_status
                    if backend == "yandex"
                    else self.public_status["aisis_status"]
                )
            except Exception as error:
                _LOGGER.exception(
                    "Announcement preparation failed", exc_info=exception_info(error)
                )
                self.failed(error)

    def aisis_ready(self) -> bool:
        """Require an authenticated receipt matching all prepared clip keys."""
        aisis = self.settings.get("aisis", {})
        return (
            aisis.get("ready") is True
            and set(aisis.get("keys", []))
            == {clip.key for clip in self.cache.clips.values()}
            and len(self.cache.clips) == len(PHRASES)
        )

    def in_area(self, entity_id: str) -> bool:
        """Resolve entity or device area for automatic speaker choice."""
        registry = entity_registry.async_get(self.hass)
        entry = registry.async_get(entity_id)
        if not entry:
            return False
        area = entry.area_id
        if not area and entry.device_id:
            device = device_registry.async_get(self.hass).async_get(entry.device_id)
            area = device.area_id if device else None
        return area == self.config["area"]

    def speaker_candidates(self, *, explicit: bool) -> dict[str, str]:
        """List available speakers, applying room rules only to auto choice."""
        candidates = {}
        for backend in ("yandex", "aisis"):
            entity = self.config[backend + "_entity"]
            state = self.hass.states.get(entity)
            if (
                not state
                or state.state in ("unknown", "unavailable")
                or (not explicit and not self.in_area(entity))
            ):
                continue
            if state.attributes.get("restored"):
                continue
            if backend == "aisis" and not self.hass.states.is_state(
                self.config["aisis_connected_entity"], "on"
            ):
                continue
            candidates[backend] = entity
        return candidates

    def speaker(self) -> tuple[str, str]:
        """Honor the dedicated selector before considering automatic choice."""
        choice = self.hass.states.get(self.config["backend_entity"])
        choice = choice.state if choice else "Автоматически"
        candidates = self.speaker_candidates(explicit=choice in ("Яндекс", "AISIS"))
        if choice in ("Яндекс", "AISIS"):
            backend = "yandex" if choice == "Яндекс" else "aisis"
            if backend in candidates:
                return backend, candidates[backend]
            raise ProviderNotReadyError("selected_" + backend + "_speaker_unavailable")
        for backend in ("aisis", "yandex"):
            if backend in candidates and self.hass.states.is_state(
                candidates[backend], "playing"
            ):
                return backend, candidates[backend]
        for backend in ("yandex", "aisis"):
            if backend in candidates:
                return backend, candidates[backend]
        message = "living_room_speaker_unavailable"
        raise ProviderNotReadyError(message)

    async def call(
        self,
        service: str,
        entity: str,
        *,
        deadline: float,
        guard: Callable[[], bool] | None = None,
        **data: Any,
    ) -> bool:
        """Call a media service within the remaining acknowledgement budget."""
        return await self.services.call(
            ("media_player", service),
            {"entity_id": entity, **data},
            deadline=deadline,
            guard=guard,
        )

    def recovery_reason(self, entity: str, status: str) -> str:
        """Retain per-backend recovery diagnostic codes."""
        backend = "yandex" if entity in self.yandex_entities else "aisis"
        return f"{backend}_volume_recovery_{status}"

    @staticmethod
    def volume_recovered(state: State, pending: VolumeRestore) -> bool:
        """Accept a confirmed restore or a user's distinct level or mute."""
        volume = state.attributes.get("volume_level")
        if not reliable_volume(state):
            return False
        at_original = can_restore_volume(volume, pending.original, muted=False)
        at_override = can_restore_volume(volume, pending.applied, muted=False)
        muted = state.attributes.get("is_volume_muted") is True
        if pending.expect_mute:
            # Yandex may report mute before its remembered volume echo.
            return (muted and at_original) or (not at_original and not at_override)
        return muted or at_original or not at_override

    @callback
    def observe_recovery(self, event: Event[EventStateChangedData]) -> None:
        """Retire a proven write even when no next label or remote key samples it."""
        state = event.data["new_state"]
        if state is None:
            return
        entity = state.entity_id
        self.reconcile_initial(state)
        pending = self.volume_recovery.get(entity)
        if pending is None or state.last_updated_timestamp < pending.admitted:
            return
        if isinstance(pending, ManualVolume):
            settled = pending.confirmed(state, event.data["old_state"])
        else:
            settled = entity not in self.pending_remutes and self.volume_recovered(
                state, pending
            )
        if settled:
            self.volume_recovery.pop(entity)

    def reconcile_initial(self, state: State, *, requested: bool = False) -> None:
        """Recover an observed late write once, or yield to a newer human level."""
        entity = state.entity_id
        prior = self.late_initials.get(entity)
        if prior is None or self.closing or not reliable_volume(state):
            return
        if prior.at_baseline(state):
            if (
                prior.override_observed
                and state.last_updated_timestamp >= prior.initial_admitted
            ):
                prior.relinquish_volume()
                self.late_initials.pop(entity)
            elif requested and time.monotonic() >= prior.cleanup_deadline:
                # A fresh request may retry after the bounded readback window.
                # The old command cannot be recalled; no later autonomous write
                # is allowed to claim this released baseline.
                self.late_initials.pop(entity)
            return
        if state.last_updated_timestamp < prior.initial_admitted:
            return
        if not prior.owns_level(state):
            if prior.override_observed:
                prior.relinquish_volume()
                self.late_initials.pop(entity)
            elif time.monotonic() >= prior.cleanup_deadline:
                self.late_initials.pop(entity)
            else:
                # The accepted write can still follow this newer human report.
                prior.old_volume = state.attributes["volume_level"]
                prior.muted_before = bool(state.attributes.get("is_volume_muted"))
                prior.initial_preempted = True
            return
        # Observing our write does not depend on time left to recover it.
        prior.override_observed = True
        if (
            self.active_label is not None and self.active_label.entity == entity
        ) or entity in self.pending_remutes:
            return
        now = time.monotonic()
        if prior.cleanup_deadline - now <= self.services.limit:
            if not requested:
                return
            # Leave a full acknowledgement opportunity; only a fresh request
            # can grant another recovery window.
            prior.cleanup_deadline = now + ATTEMPT_BUDGET
        prior.recovery_deadline = prior.cleanup_deadline
        prior.applied = state.attributes["volume_level"]
        # Keep the accepted initial write until native restore admission creates
        # its successor. The scheduled task may expire or be cancelled first.
        self.start_recovery(prior, initial=True)

    def check_aisis_volume_recovery(
        self, state: State, *, label: bool = False, target: str | None = None
    ) -> None:
        """Check pending speech restores before either labels or quiet cues."""
        self.reconcile_initial(state, requested=True)
        prior = self.late_initials.get(state.entity_id)
        if (
            (
                prior is not None
                and not (
                    label
                    and prior.at_baseline(state)
                    and can_restore_volume(
                        self.label_volume(
                            state.attributes["volume_level"], target=target
                        ),
                        prior.applied,
                        muted=False,
                    )
                )
            )
            or state.entity_id in self.pending_remutes
            or state.entity_id in self.selecting_volume
        ):
            raise ProviderNotReadyError(
                self.recovery_reason(state.entity_id, "pending")
            )
        pending = self.volume_recovery.get(state.entity_id)
        if pending is None:
            return
        settled = (
            pending.confirmed(state, None)
            if isinstance(pending, ManualVolume)
            else self.volume_recovered(state, pending)
        )
        if (
            not settled
            and isinstance(pending, ManualVolume)
            and not self.manual_writes
            and not self.services.pending
            and time.monotonic() >= pending.cleanup_deadline
            and reliable_volume(state)
            and can_restore_volume(
                state.attributes["volume_level"],
                pending.selected,
                muted=bool(state.attributes.get("is_volume_muted")),
            )
        ):
            # Coalesced writes can leave the chosen audible level unchanged.
            # A fresh request may use it after the bounded uncertainty window.
            settled = True
        if settled:
            self.volume_recovery.pop(state.entity_id)
            return
        raise ProviderNotReadyError(self.recovery_reason(state.entity_id, "pending"))

    @staticmethod
    def observed_playback(state: State | None) -> bool:
        """Ignore cached startup states and optimistic cloud-only reports."""
        return bool(
            state
            and state.state == "playing"
            and not state.attributes.get("restored")
            and not state.attributes.get("assumed_state")
        )

    def label_source_playing(self, entity_id: str) -> bool:
        """Use the shared room-aware media check for target labels."""
        return self.entity_has_media(entity_id)

    def label_volume(
        self,
        old_volume: float,
        *,
        entities: list[str] | None = None,
        target: str | None = None,
    ) -> float:
        """Limit TV/Kodi to four without raising a quieter general policy."""
        level = self.general_label_volume(old_volume, entities=entities)
        return min(level, 0.4) if target in ("tv", "kodi") else level

    def general_label_volume(
        self, old_volume: float, *, entities: list[str] | None = None
    ) -> float:
        """Sample room playback before a label changes music or speaker volume."""
        if entities is None:
            entities = self.config.get("playback_entities")
        if entities is None:
            target = self.hass.states.get(self.config["target_entity"])
            attributes = target.attributes if target is not None else {}
            if "remote_announcement_playback_entities" in attributes:
                entities = attributes["remote_announcement_playback_entities"]
            else:
                return speech_volume(old_volume, self.config["volume_floor"])
        if not isinstance(entities, (list, tuple)) or not all(
            isinstance(entity, str)
            and entity.startswith("media_player.")
            and valid_entity_id(entity)
            for entity in entities
        ):
            return 0.4
        return (
            0.6
            if any(self.label_source_playing(entity) for entity in entities)
            else 0.4
        )

    def entity_has_media(self, entity_id: str) -> bool:
        """Distinguish real room media from stale reports and native Alice speech."""
        state = self.hass.states.get(entity_id)
        if state is None or not self.observed_playback(state):
            return False
        attrs = state.attributes
        # Samsung publishes its selected Cast/Android/MA owner. The
        # projector publishes Kodi. Check the actual source as well as
        # display power because the facade does not forward restored flags.
        if "media_control_entity_id" in attrs or "paired_player_entity_id" in attrs:
            owner = attrs.get(
                "media_control_entity_id", attrs.get("paired_player_entity_id")
            )
            if not owner or not self.observed_playback(self.hass.states.get(owner)):
                return False
        # Yandex native speech and cues use Alice, independently of the
        # media player. A speech-only echo has no underlying player content.
        return not (
            entity_id in self.yandex_entities
            and attrs.get("alice_state") in ("SPEAKING", "NONE")
            # Match start_wave in packages/music_remote.yaml: an identified
            # radio/playlist is content even without an item ID or title.
            and not attrs.get("media_content_id")
            and not attrs.get("media_title")
            and not attrs.get("media_content_type")
            and not attrs.get("media_playlist")
            and not attrs.get("media_duration")
        )

    # Preserve target-label and room-announcement keyword interfaces.
    def playback(  # noqa: PLR0913
        self,
        backend: str,
        entity: str,
        *,
        playback_entities: list[str] | None = None,
        budget: float | None = None,
        native_music: bool = False,
        target: str | None = None,
    ) -> SpeechPlayback:
        """Validate speaker capabilities and snapshot recoverable playback."""
        before = self.hass.states.get(entity)
        if before is None:
            message = "speaker_unavailable"
            raise ProviderNotReadyError(message)
        self.check_aisis_volume_recovery(before, label=True, target=target)
        muted_before = bool(before.attributes.get("is_volume_muted"))
        if backend == "yandex" and "alice_state" not in before.attributes:
            message = "yandex_local_speech_connection_unavailable"
            raise ProviderNotReadyError(message)
        old_volume = before.attributes.get("volume_level")
        if old_volume is None:
            message = "speaker_volume_unknown"
            raise ProviderNotReadyError(message)
        if backend == "aisis" and (muted_before or old_volume < AISIS_MINIMUM_VOLUME):
            message = "aisis_cannot_restore_muted_or_invalid_volume"
            raise ProviderNotReadyError(message)
        applied = self.label_volume(
            old_volume, entities=playback_entities, target=target
        )
        pause = (
            not native_music
            and self.config["music_mode"] == "pause"
            and before.state == "playing"
        )
        if pause and not before.attributes.get("media_content_id"):
            message = "cannot_restore_unknown_music"
            raise ProviderNotReadyError(message)
        playback = SpeechPlayback(
            before, applied, pause=pause, verify_volume=True, budget=budget
        )
        prior = self.late_initials.pop(entity, None)
        if prior is not None:
            # Join the same accepted write without dispatching it again.
            playback.raised = True
            playback.initial_admitted = prior.initial_admitted
            playback.initial_deadline = prior.cleanup_deadline
        return playback

    async def prepare_playback(self, playback: SpeechPlayback) -> None:
        """Apply the optional pause and temporary speech volume."""
        if playback.pause:
            # The device may pause before its service acknowledgement times out.
            # Recovery still checks the actual state and original content.
            playback.paused = True
            await self.call(
                "media_pause", playback.entity, deadline=playback.work_deadline
            )
        if playback.applied != playback.old_volume or playback.muted_before:
            # Yandex volume_set lifts volume-zero mute and keeps the remembered
            # music level; restore both that level and mute after speech.
            def admit_volume() -> bool:
                state = self.hass.states.get(playback.entity)
                if (
                    self.closing
                    or playback.user_changed_volume
                    or state is None
                    or not playback.at_baseline(state)
                ):
                    playback.user_changed_volume = True
                    return False
                playback.initial_admitted = time.time()
                playback.raised = True
                return True

            admitted = playback.raised or await self.call(
                "volume_set",
                playback.entity,
                volume_level=playback.applied,
                deadline=playback.work_deadline,
                guard=admit_volume,
            )
            if (
                admitted
                and not self.at_label_volume(playback)
                and not playback.user_changed_volume
            ):
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        playback.initial_feedback.wait(),
                        max(0, playback.work_deadline - time.monotonic()),
                    )

    async def wait_for_completion(
        self,
        backend: str,
        playback: SpeechPlayback,
        clip: Clip,
        target: str,
        dispatch_ms: int,
    ) -> None:
        """Observe native completion within the cached clip time budget."""
        status = {
            "target": target,
            "speaker": playback.entity,
            "dispatch_ms": dispatch_ms,
        }
        if backend != "yandex":
            # Quasar accepts the request before its native TTS buffer finishes.
            await asyncio.sleep(
                playback.completion_wait(clip.duration + COMPLETION_MARGIN)
            )
            self.update(
                "sent_unconfirmed",
                **status,
                reason="aisis_has_no_speech_completion_event",
            )
            return
        try:
            await asyncio.wait_for(
                playback.ended.wait(),
                playback.completion_wait(clip.duration + COMPLETION_MARGIN),
            )
        except TimeoutError:
            self.update(
                "sent_unconfirmed", **status, reason="speaker_completion_not_observed"
            )
        else:
            self.update("ready", **status)

    def at_label_volume(self, playback: SpeechPlayback) -> bool:
        """Require the configured audible level after a manual selection."""
        state = self.hass.states.get(playback.entity)
        return bool(
            state
            and reliable_volume(state)
            and can_restore_volume(
                state.attributes["volume_level"],
                playback.applied,
                muted=state.attributes.get("is_volume_muted", False),
            )
        )

    def volume_unchanged(self, playback: SpeechPlayback, expected: float) -> bool:
        """Require our temporary volume and preserve later human changes."""
        now = self.hass.states.get(playback.entity)
        return bool(
            now
            and reliable_volume(now)
            and playback.raised
            and not playback.user_changed_volume
            and can_restore_volume(
                now.attributes.get("volume_level"),
                expected,
                muted=now.attributes.get("is_volume_muted", False),
            )
        )

    def register_volume_service(self) -> None:
        """Register the authorized speaker-volume action and its optional result."""
        self.hass.services.async_register(
            DOMAIN,
            "adopt_label_volume",
            self.adopt_label_volume,
            schema=vol.Schema(
                {
                    vol.Required("entity_id"): cv.entity_id,
                    vol.Required("volume_level"): vol.All(
                        vol.Coerce(float), vol.Range(min=0, max=1)
                    ),
                }
            ),
            supports_response=SupportsResponse.OPTIONAL,
        )

    async def adopt_label_volume(self, call: ServiceCall) -> dict[str, str]:
        """Transfer an observed temporary label level to the matching remote digit."""
        entity = call.data["entity_id"]
        if call.context.user_id:
            user = await self.hass.auth.async_get_user(call.context.user_id)
            if user is None:
                raise UnknownUser(context=call.context)
            if not user.is_admin and not user.permissions.check_entity(
                entity, POLICY_CONTROL
            ):
                raise Unauthorized(
                    context=call.context, entity_id=entity, permission=POLICY_CONTROL
                )
        if self.closing or call.data["volume_level"] <= 0:
            return {"status": "not_applicable"}
        async with self.selection_lock:
            if self.closing:
                return {"status": "not_applicable"}
            pending = self.volume_recovery.get(entity)
            playback = self.active_label
            remute = self.pending_remutes.get(entity)
            late = self.late_initials.get(entity)
            current = self.hass.states.get(entity)
            if (
                isinstance(pending, VolumeRestore)
                and remute is None
                and late is None
                and (playback is None or playback.entity != entity)
                and current is not None
                and self.volume_recovered(current, pending)
            ):
                # The restore has already settled. A matching audible digit
                # needs neither another write nor a new, unconfirmable fence.
                self.volume_recovery.pop(entity)
                pending = None
                if can_restore_volume(
                    current.attributes["volume_level"],
                    call.data["volume_level"],
                    muted=bool(current.attributes.get("is_volume_muted")),
                ):
                    return {"status": "kept"}
            if (
                not pending
                and not remute
                and not late
                and (playback is None or playback.entity != entity)
            ):
                return {"status": "not_applicable"}
            selected = call.data["volume_level"]
            if playback is not None and playback.entity == entity:
                current = self.hass.states.get(entity)
                adopt_current = (
                    pending is None
                    and remute is None
                    and late is None
                    and current is not None
                    and reliable_volume(current)
                    and can_restore_volume(
                        current.attributes["volume_level"],
                        selected,
                        muted=bool(current.attributes.get("is_volume_muted")),
                    )
                    and (
                        not playback.raised
                        or can_restore_volume(selected, playback.applied, muted=False)
                    )
                )
                if adopt_current:
                    playback.relinquish_volume()
                    return {"status": "kept"}
            if not self.hass.services.has_service("media_player", "volume_set"):
                message = "speaker_volume_service_unavailable"
                raise ProviderNotReadyError(message)
            self.selecting_volume.add(entity)
            try:
                await self.handoff_volume(call, pending)
                return {"status": "sent"}
            finally:
                self.selecting_volume.discard(entity)

    async def handoff_volume(
        self, call: ServiceCall, pending: VolumeRestore | ManualVolume | None
    ) -> None:
        """Dispatch each user choice once, independently of a missing earlier echo."""
        entity, selected = call.data["entity_id"], call.data["volume_level"]
        previous_levels: set[float] = set()
        mute_levels: set[float] = set()
        if isinstance(pending, VolumeRestore):
            if pending.expect_mute or pending.original == 0:
                mute_levels.update((pending.original, pending.applied))
            previous_levels.update((pending.original, pending.applied))
            if can_restore_volume(selected, pending.applied, muted=False):
                # When selecting the still-visible temporary level, give the previous
                # restore one ACK window to distinguish a later equal-volume echo.
                with suppress(ProviderNotReadyError):
                    await self.wait_volume_echo(
                        entity, pending, time.monotonic() + self.services.limit
                    )
        elif isinstance(pending, ManualVolume):
            mute_levels.update(pending.pending_mute_levels)
            previous_levels.update(pending.previous_levels)
            previous_levels.add(pending.selected)
        remute = self.pending_remutes.get(entity)
        # An admitted native restore holds this lock only for its bounded ACK.
        async with remute[0].remute_lock if remute else nullcontext():
            if self.closing:
                message = "speaker_recovery_stopped"
                raise ProviderNotReadyError(message)
            if not self.hass.services.has_service("media_player", "volume_set"):
                message = "speaker_volume_service_unavailable"
                raise ProviderNotReadyError(message)
            late = self.late_initials.pop(entity, None)
            if late:
                previous_levels.add(late.applied)
                previous_levels.add(late.old_volume)
            current_recovery = self.volume_recovery.get(entity)
            if isinstance(current_recovery, VolumeRestore) and (
                current_recovery.expect_mute or current_recovery.original == 0
            ):
                mute_levels.update(
                    (current_recovery.original, current_recovery.applied)
                )
            playback = self.active_label
            if playback and playback.entity == entity:
                playback.relinquish_volume(previous_levels)
            if remute:
                # Its original level may have been dispatched while we waited.
                previous_levels.update((remute[0].old_volume, remute[0].applied))
                remute[0].user_changed_volume = True
                remute[1].cancel()
            before = self.hass.states.get(entity)
            if before and reliable_volume(before):
                previous_levels.add(before.attributes["volume_level"])
            previous_writes = (
                pending if isinstance(pending, ManualVolume) else None,
                late,
                playback if playback and playback.entity == entity else None,
                remute[0] if remute else None,
            )
            deadline = max(
                (
                    time.monotonic() + ATTEMPT_BUDGET + REMUTE_GRACE,
                    *(write.cleanup_deadline for write in previous_writes if write),
                )
            )
            # Admission precedes the user's actual native dispatch, including lost ACKs.
            manual = ManualVolume(
                selected,
                frozenset(previous_levels),
                before,
                frozenset(mute_levels),
                cleanup_deadline=deadline,
            )
            self.volume_recovery[entity] = manual
            await self.send_manual_volume(call)
        current = self.hass.states.get(entity)
        if (
            self.volume_recovery.get(entity) is manual
            and current
            and manual.confirmed(current, None)
        ):
            self.volume_recovery.pop(entity)

    async def send_manual_volume(self, call: ServiceCall) -> None:
        """Bound this command's own ACK independently of previous writes."""
        task = self.hass.async_create_background_task(
            self.hass.services.async_call(
                "media_player",
                "volume_set",
                dict(call.data),
                blocking=True,
                context=call.context,
            ),
            "remote-manual-speaker-volume",
            eager_start=True,
        )
        self.manual_writes.add(task)

        def finished(done: asyncio.Task) -> None:
            self.manual_writes.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        try:
            done, _ = await asyncio.wait({task}, timeout=ATTEMPT_BUDGET)
            if not done:
                raise ServiceTimeoutError
            task.result()
        finally:
            if not task.done():
                task.cancel()

    async def confirm_restored_volume(
        self, playback: SpeechPlayback, expected: VolumeRestore
    ) -> None:
        """Wait only while this transaction still owns the restore."""
        if self.volume_recovery.get(playback.entity) is expected:
            await self.wait_volume_echo(
                playback.entity, expected, playback.recovery_deadline
            )

    async def wait_volume_echo(
        self, entity: str, expected: VolumeRestore, deadline: float
    ) -> State:
        """Wait for one authoritative level or a distinct manual change."""
        if self.closing:
            message = "speaker_recovery_stopped"
            raise ProviderNotReadyError(message)
        confirmed = asyncio.Event()
        self.volume_waiters.add(confirmed)
        matched = None

        @callback
        def observe(event: Event[EventStateChangedData] | None = None) -> None:
            nonlocal matched
            state = event.data["new_state"] if event else self.hass.states.get(entity)
            if (
                matched is None
                and state
                and not state.attributes.get("restored")
                and not state.attributes.get("assumed_state")
                and self.volume_recovered(state, expected)
            ):
                matched = state
                confirmed.set()

        unsubscribe = async_track_state_change_event(self.hass, [entity], observe)
        try:
            observe()
            if not confirmed.is_set():
                await asyncio.wait_for(
                    confirmed.wait(),
                    max(0.0, deadline - time.monotonic()),
                )
        except TimeoutError as error:
            message = self.recovery_reason(entity, "unconfirmed")
            raise ProviderNotReadyError(message) from error
        else:
            if self.closing or matched is None:
                message = "speaker_recovery_stopped"
                raise ProviderNotReadyError(message)
            return matched
        finally:
            self.volume_waiters.discard(confirmed)
            unsubscribe()

    def remembered_level_observed(self, playback: SpeechPlayback) -> bool:
        """Only a live positive Yandex report updates its remembered unmute level."""
        state = self.hass.states.get(playback.entity)
        return bool(
            not self.closing
            and state
            and state.state not in {"unknown", "unavailable"}
            and state.attributes.get("alice_state")
            and not state.attributes.get("assumed_state")
            and not state.attributes.get("restored")
            and playback.old_volume > 0
            and self.volume_unchanged(playback, playback.old_volume)
        )

    async def restore_remembered_mute(self, playback: SpeechPlayback) -> None:
        """Restore volume, then dispatch zero only after its positive local echo."""
        entity = playback.entity
        deadline = playback.cleanup_deadline
        expected = VolumeRestore(playback.old_volume, playback.applied)
        try:
            async with playback.remute_lock:

                def admit_level() -> bool:
                    if (
                        self.closing
                        or not self.volume_unchanged(playback, playback.applied)
                        or (
                            self.late_initials.get(entity) is playback
                            and time.monotonic() >= playback.recovery_deadline
                        )
                    ):
                        return False
                    self.volume_recovery[entity] = expected
                    if self.late_initials.get(entity) is playback:
                        self.late_initials.pop(entity)
                    return True

                if not await self.call(
                    "volume_set",
                    entity,
                    volume_level=playback.old_volume,
                    deadline=playback.recovery_deadline,
                    guard=admit_level,
                ):
                    return
            if self.volume_recovery.get(entity) is not expected:
                return
            observed = await self.wait_volume_echo(entity, expected, deadline)
            if self.volume_recovery.get(entity) is not expected:
                return
            if not can_restore_volume(
                observed.attributes.get("volume_level"),
                playback.old_volume,
                muted=observed.attributes.get("is_volume_muted", False),
            ):
                self.volume_recovery.pop(entity, None)
                return
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                async with playback.remute_lock:
                    if self.closing or playback.user_changed_volume:
                        return

                    expected = VolumeRestore(
                        playback.old_volume, playback.applied, expect_mute=True
                    )

                    def admit_mute() -> bool:
                        if (
                            entity in self.selecting_volume
                            or time.monotonic() >= deadline
                            or not self.remembered_level_observed(playback)
                        ):
                            return False
                        self.volume_recovery[entity] = expected
                        return True

                    if self.remembered_level_observed(playback):
                        await self.call(
                            "volume_mute",
                            entity,
                            is_volume_muted=True,
                            deadline=deadline,
                            guard=admit_mute,
                        )
            if self.volume_recovery.get(entity) is not expected:
                return
            await self.wait_volume_echo(entity, expected, deadline)
            if (
                self.volume_recovery.get(entity) is expected
                and not playback.user_changed_volume
            ):
                self.volume_recovery.pop(entity, None)
        finally:
            self.release_recovery(entity, asyncio.current_task())

    def release_recovery(self, entity: str, done: asyncio.Task | None) -> None:
        """Release only this generation's recovery ownership."""
        pending = self.pending_remutes.get(entity)
        if pending is not None and pending[1] is done:
            self.pending_remutes.pop(entity)

    def start_recovery(
        self, playback: SpeechPlayback, *, initial: bool = False
    ) -> asyncio.Task[None]:
        """Release only the completed task, even if cancelled before startup."""
        task = self.hass.async_create_background_task(
            self.restore_volume(playback, background=True)
            if initial and not playback.muted_before
            else self.restore_remembered_mute(playback),
            "remote-announcements-volume-recovery",
            eager_start=False,
        )
        self.pending_remutes[playback.entity] = (playback, task)

        @callback
        def consume(done: asyncio.Task[None]) -> None:
            self.release_recovery(playback.entity, done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(consume)
        return task

    async def finish_remute(self, playback: SpeechPlayback) -> None:
        """Retain one bounded late continuation without prolonging the label."""
        task = self.start_recovery(playback)
        done, _ = await asyncio.wait(
            {task}, timeout=max(0, playback.recovery_deadline - time.monotonic())
        )
        if task in done:
            if not task.cancelled():
                task.result()
            return
        raise ProviderNotReadyError(
            self.recovery_reason(playback.entity, "unconfirmed")
        )

    async def restore_volume(
        self,
        playback: SpeechPlayback,
        *,
        report_status: bool = True,
        background: bool = False,
    ) -> None:
        """Restore within budget; allow unmuted foreground cleanup during close."""
        if playback.initial_admitted is not None and not playback.user_changed_volume:
            state = self.hass.states.get(playback.entity)
            if state and playback.owns_level(state):
                playback.applied = state.attributes["volume_level"]
            elif not playback.override_observed and not self.closing:
                if (
                    state is not None
                    and reliable_volume(state)
                    and state.last_updated_timestamp >= playback.initial_admitted
                    and not playback.at_baseline(state)
                ):
                    # The speech observer is already detached. Preserve a human
                    # report arriving before this recovery task gets its turn.
                    playback.old_volume = state.attributes["volume_level"]
                    playback.muted_before = bool(
                        state.attributes.get("is_volume_muted")
                    )
                    playback.initial_preempted = True
                # The provider accepted the initial write but has not reported it.
                # A matching new label cannot renew the lost write's bound.
                playback.cleanup_deadline = playback.initial_deadline
                self.late_initials[playback.entity] = playback
                playback.recovery_failed = True
                playback.recovery_reason = self.recovery_reason(
                    playback.entity, "unconfirmed"
                )
                if report_status:
                    self.update("recovery_unconfirmed", reason=playback.recovery_reason)
                return
        if not self.volume_unchanged(playback, playback.applied):
            return
        verify_volume = (
            playback.verify_volume or playback.entity in self.yandex_entities
        )
        try:
            if playback.muted_before:
                await self.finish_remute(playback)
                return
            expected = VolumeRestore(playback.old_volume, playback.applied)

            def admit_restore() -> bool:
                if (self.closing and background) or not self.volume_unchanged(
                    playback, playback.applied
                ):
                    return False
                if time.monotonic() >= playback.recovery_deadline:
                    playback.recovery_failed = True
                    playback.recovery_reason = self.recovery_reason(
                        playback.entity, "unconfirmed"
                    )
                    if report_status:
                        self.update(
                            "recovery_unconfirmed", reason=playback.recovery_reason
                        )
                    return False
                if verify_volume:
                    self.volume_recovery[playback.entity] = expected
                    if self.late_initials.get(playback.entity) is playback:
                        self.late_initials.pop(playback.entity)
                return True

            if not await self.call(
                "volume_set",
                playback.entity,
                volume_level=playback.old_volume,
                deadline=playback.recovery_deadline,
                guard=admit_restore,
            ):
                return
            if verify_volume:
                await self.confirm_restored_volume(playback, expected)
                if self.volume_recovery.get(playback.entity) is expected:
                    self.volume_recovery.pop(playback.entity, None)
        except Exception as error:
            _LOGGER.exception(
                "Announcement volume recovery failed", exc_info=exception_info(error)
            )
            playback.recovery_failed = True
            playback.recovery_reason = self.failure_reason(error)
            if report_status:
                self.failed(error)

    def music_unchanged(self, playback: SpeechPlayback) -> bool:
        """Resume only our pause of the original selected content."""
        now = self.hass.states.get(playback.entity)
        return bool(
            now
            and can_resume(
                playback.old_content,
                now.attributes.get("media_content_id"),
                now.state,
                paused_by_us=playback.paused,
            )
        )

    async def resume_music(
        self, playback: SpeechPlayback, *, report_status: bool = True
    ) -> None:
        """Recover music without waiting for volume acknowledgement."""
        if self.music_unchanged(playback):
            try:
                await self.call(
                    "media_play",
                    playback.entity,
                    deadline=playback.recovery_deadline,
                    guard=lambda: self.music_unchanged(playback),
                )
            except Exception as error:
                _LOGGER.exception(
                    "Announcement music recovery failed", exc_info=exception_info(error)
                )
                playback.recovery_failed = True
                playback.recovery_reason = self.failure_reason(error)
                if report_status:
                    self.failed(error)

    async def restore_playback(
        self, playback: SpeechPlayback, *, report_status: bool = True
    ) -> dict[str, Any]:
        """Recover controls; optionally leave reporting to the cue's own result."""
        # A lost volume acknowledgement must not postpone the original music.
        await asyncio.gather(
            self.restore_volume(playback, report_status=report_status),
            self.resume_music(playback, report_status=report_status),
        )
        elapsed = time.monotonic() - playback.started
        values = {
            "controller_elapsed_ms": round(elapsed * 1000),
            "controller_budget_seconds": playback.budget,
            "controller_deadline_missed": elapsed > playback.budget,
            "pending_service_count": len(self.services.pending),
        }
        if report_status:
            self.update(
                "recovery_unconfirmed"
                if playback.recovery_failed or self.services.pending
                else self.status,
                **values,
            )
        return {**values, "recovery_reason": playback.recovery_reason}

    def is_current(self, target: str, generation: int) -> bool:
        """Reject closed or superseded announcement attempts."""
        return (
            not self.closing
            and target == self.current_target()
            and generation == self.generation
        )

    def yandex_command(self, clip: Clip) -> dict[str, Any]:
        """Require native response support before changing music or volume."""
        if (
            not self.hass.services.has_service("yandex_station", "send_command")
            or self.hass.services.supports_response("yandex_station", "send_command")
            is SupportsResponse.NONE
        ):
            message = "yandex_native_response_service_unavailable"
            raise ProviderNotReadyError(message)
        return dialogs_command(self.settings, clip.key)

    async def announce(self, target: str) -> None:
        """Serialize spoken labels with quiet cues and their volume recovery."""
        async with self.playback_lock:
            await self._announce(target)

    async def _announce(self, target: str) -> None:
        """Dispatch the latest cached label and always attempt guarded recovery."""
        # Never queue stale speech after a later confirmed target has superseded it.
        generation = self.generation
        if not self.is_current(target, generation):
            return
        if self.services.pending:
            message = "speaker_service_recovery_pending"
            raise ProviderNotReadyError(message)
        clip = self.cache.get(target)
        if clip is None:
            message = "cache_not_ready"
            raise ProviderNotReadyError(message)
        backend, entity = self.speaker()
        if backend == "yandex":
            payload = self.yandex_command(clip)
        elif not self.aisis_ready():
            message = "needs_aisis_cache_install"
            raise ProviderNotReadyError(message)
        playback = self.playback(backend, entity, target=target)
        unsubscribe = async_track_state_change_event(
            self.hass, [entity], playback.observe
        )
        self.active_label = playback

        def may_speak() -> bool:
            return (
                self.is_current(target, generation)
                and entity not in self.volume_recovery
                and not playback.initial_preempted
                and self.at_label_volume(playback)
            )

        try:
            await self.prepare_playback(playback)
            if not may_speak():
                self.update("superseded", target=target)
                return
            if backend == "yandex":
                sent = await self.services.call(
                    ("yandex_station", "send_command"),
                    {"entity_id": entity, **payload},
                    deadline=playback.work_deadline,
                    guard=may_speak,
                    response_validator=validate_native_response,
                )
            else:
                sent = await self.services.call(
                    ("aisis_speaker", "speak"),
                    {
                        "duid": entity.removeprefix(
                            "media_player.aisis_speaker_"
                        ).upper(),
                        "text": clip.marker,
                    },
                    deadline=playback.work_deadline,
                    guard=may_speak,
                )
            if not sent:
                self.update("superseded", target=target)
                return
            dispatch_ms = round((time.monotonic() - playback.started) * 1000)
            await self.wait_for_completion(backend, playback, clip, target, dispatch_ms)
        finally:
            unsubscribe()
            try:
                await self.restore_playback(playback)
            finally:
                self.active_label = None
                state = self.hass.states.get(entity)
                if state is not None:
                    self.reconcile_initial(state)


class ManifestView(HomeAssistantView):
    """Expose the five nonprivate cached-label descriptions."""

    url = "/api/remote_announcements/manifest"
    name = "api:remote_announcements:manifest"
    requires_auth = False

    def __init__(self, manager: Manager) -> None:
        """Read only the manager cache, without exposing provider settings."""
        self.manager = manager

    async def get(self, _request: web.Request) -> web.Response:
        """Publish only fixed-label clip metadata and hashes."""
        clips = self.manager.cache.clips
        if len(clips) != len(PHRASES):
            raise web.HTTPServiceUnavailable
        # Only five fixed labels and hashes are public, with no settings or tokens.
        return web.json_response(
            {
                "voice_id": VOICE_ID,
                "clips": {
                    target: {
                        "key": clip.key,
                        "sha256": clip.sha256,
                        "duration": clip.duration,
                    }
                    for target, clip in clips.items()
                },
            }
        )


class ClipView(HomeAssistantView):
    """Expose prepared fixed-label audio without provider credentials."""

    url = "/api/remote_announcements/audio/{key}.ogg"
    name = "api:remote_announcements:audio"
    requires_auth = False

    def __init__(self, manager: Manager) -> None:
        """Serve only keys present in the prepared cache."""
        self.manager = manager

    async def get(self, _request: web.Request, key: str) -> web.FileResponse:
        """Return a prepared Opus clip or fail for an unknown key."""
        clip = next(
            (clip for clip in self.manager.cache.clips.values() if clip.key == key),
            None,
        )
        if clip is None:
            raise web.HTTPNotFound
        return web.FileResponse(
            clip.path,
            headers={
                "Content-Type": "audio/ogg",
                "Cache-Control": "public, max-age=31536000, immutable",
            },
        )
