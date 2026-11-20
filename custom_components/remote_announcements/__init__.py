"""
Cached remote-target speech and cues with serialized, guarded speaker recovery.

Home Assistant target changes and remote rejections share the playback lock.
Device acknowledgements do not prove state readback; delayed command echoes and
cancel-resistant provider calls retain ownership until their recovery settles.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.tts import async_get_media_source_audio
from homeassistant.components.tts.media_source import generate_media_source_id
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import SupportsResponse, callback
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
from .rejection import CUE_BUDGET, STATE_ECHO_SECONDS, RejectionQueue, play_rejection
from .service_calls import ServiceCalls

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


@dataclass
class RestoreEcho:
    """A restore command whose level Home Assistant has not shown yet."""

    confirmed: asyncio.Event
    unsubscribe: Callable[[], None]
    # Home Assistant still shows the original level and never showed the temporary
    # one, so that original level is a correct baseline until the temporary one
    # appears.
    unseen: bool
    owned_state: State | None = None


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
        self.work_deadline = self.recovery_deadline - RECOVERY_RESERVE
        self.recovery_failed = False
        self.recovery_reason: str | None = None
        self.speaking, self.ended = asyncio.Event(), asyncio.Event()
        self.override_observed, self.user_changed_volume = False, False
        # Cues set this: their lowering can reach the speaker without Home
        # Assistant ever showing it, and recovery must still undo it.
        self.restore_unconfirmed_lowering = False
        self.previous_restore: RestoreEcho | None = None
        self.pending_lowering: tuple[asyncio.Task[bool], ...] = ()

    @callback
    def observe(self, event: Event[EventStateChangedData]) -> None:
        """Observe speech completion and later human volume changes."""
        state = event.data.get("new_state")
        if state is None:
            return
        previous_owned = (
            self.previous_restore is not None
            and state is self.previous_restore.owned_state
        )
        if self.raised:
            at_override = can_restore_volume(
                state.attributes.get("volume_level"),
                self.applied,
                muted=state.attributes.get("is_volume_muted", False),
            )
            if at_override:
                self.override_observed = True
            elif self.override_observed and not previous_owned:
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
        self.public_status = {"voice": "Брачо", "physical_latency_verified": False}
        self.listeners = set()
        self.unsubscribe = None
        self.generation = 0
        self.closing = False
        self.services = ServiceCalls(hass)
        self.aisis_volume_recovery: dict[str, tuple[float, float]] = {}
        self.restore_echo: dict[str, RestoreEcho] = {}
        self.volume_recovery_tasks: set[asyncio.Task[None]] = set()

    async def close(self) -> None:
        """Stop target listening while retaining unfinished provider ownership."""
        self.closing = True
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None
        await asyncio.gather(
            self.queue.stop(grace_seconds=ATTEMPT_BUDGET),
            self.rejections.stop(grace_seconds=CUE_BUDGET),
        )
        await self.services.close(0.05)
        if self.volume_recovery_tasks:
            await asyncio.wait(self.volume_recovery_tasks, timeout=0.05)
        for entity in list(self.restore_echo):
            self.clear_restore_echo(entity)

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

    @staticmethod
    def volume_recovered(state: State, original: float, applied: float) -> bool:
        """Accept the original level, a human mute or any level that is not ours."""
        volume = state.attributes.get("volume_level")
        valid_volume = (
            state.state not in ("unknown", "unavailable")
            and isinstance(volume, (int, float))
            and not isinstance(volume, bool)
            and 0.0 <= volume <= 1.0
        )
        return valid_volume and (
            state.attributes.get("is_volume_muted") is True
            or can_restore_volume(volume, original, muted=False)
            or not can_restore_volume(volume, applied, muted=False)
        )

    def check_aisis_volume_recovery(self, state: State) -> None:
        """Reject stale volume after an unconfirmed restore of this entity."""
        pending = self.aisis_volume_recovery.get(state.entity_id)
        if pending is None:
            return
        original, applied = pending
        if self.volume_recovered(state, original, applied):
            self.aisis_volume_recovery.pop(state.entity_id)
            return
        message = "aisis_volume_recovery_pending"
        raise ProviderNotReadyError(message)

    def track_restore_echo(self, playback: SpeechPlayback) -> None:
        """Owe the speaker's readback of a restore until HA shows a level not ours."""
        entity = playback.entity
        original, applied = playback.old_volume, playback.applied
        self.clear_restore_echo(entity)
        if can_restore_volume(original, applied, muted=False):
            # Levels this close cannot be told apart in Home Assistant.
            return
        confirmed = asyncio.Event()
        shown = self.hass.states.get(entity)
        # Home Assistant may still show a level that is not ours because our
        # lowering was never shown. Until it does, the original level it shows is
        # a correct baseline, and an event that keeps showing it proves nothing:
        # the lowering's own push may still arrive.
        unseen = shown is None or self.volume_recovered(shown, original, applied)

        @callback
        def observed(event: Event[EventStateChangedData]) -> None:
            state = event.data.get("new_state")
            if state is None:
                return
            level = state.attributes.get("volume_level")
            if (
                state.state not in ("unknown", "unavailable")
                and state.attributes.get("is_volume_muted") is not True
                and (
                    can_restore_volume(level, original, muted=False)
                    or can_restore_volume(level, applied, muted=False)
                )
            ):
                # This listener precedes the next playback's observer. Keep the
                # exact event's state, not a blanket exemption for these levels.
                echo.owned_state = state
            if not self.volume_recovered(state, original, applied):
                if state.state not in ("unknown", "unavailable") and (
                    can_restore_volume(level, applied, muted=False)
                ):
                    echo.unseen = False
                return
            if (
                echo.unseen
                and state.attributes.get("is_volume_muted") is not True
                and can_restore_volume(level, original, muted=False)
            ):
                return
            confirmed.set()
            self.clear_restore_echo(entity)

        echo = RestoreEcho(
            confirmed,
            async_track_state_change_event(self.hass, [entity], observed),
            unseen,
        )
        self.restore_echo[entity] = echo

    def clear_restore_echo(self, entity: str) -> None:
        """Forget the pending readback of this speaker's restore."""
        pending = self.restore_echo.pop(entity, None)
        if pending is not None:
            pending.unsubscribe()

    async def await_restore_echo(self, entity: str, seconds: float) -> None:
        """Never take a lowered level as the original while its restore is unseen."""
        pending = self.restore_echo.get(entity)
        if pending is None or pending.unseen:
            return
        try:
            await asyncio.wait_for(pending.confirmed.wait(), max(0.0, seconds))
        except TimeoutError as error:
            message = "speaker_volume_echo_pending"
            raise ProviderNotReadyError(message) from error

    def playback(self, backend: str, entity: str) -> SpeechPlayback:
        """Validate speaker capabilities and snapshot recoverable playback."""
        before = self.hass.states.get(entity)
        if before is None:
            message = "speaker_unavailable"
            raise ProviderNotReadyError(message)
        if backend == "aisis":
            self.check_aisis_volume_recovery(before)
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
        applied = speech_volume(old_volume, self.config["volume_floor"])
        pause = self.config["music_mode"] == "pause" and before.state == "playing"
        if pause and not before.attributes.get("media_content_id"):
            message = "cannot_restore_unknown_music"
            raise ProviderNotReadyError(message)
        playback = SpeechPlayback(
            before,
            applied,
            pause=pause,
            verify_volume=backend == "aisis",
        )
        playback.previous_restore = self.restore_echo.get(entity)
        return playback

    async def prepare_playback(self, playback: SpeechPlayback) -> None:
        """Apply the optional pause and minimum speech volume."""
        if playback.pause:
            # The device may pause before its service acknowledgement times out.
            # Recovery still checks the actual state and original content.
            playback.paused = True
            await self.call(
                "media_pause", playback.entity, deadline=playback.work_deadline
            )
        if playback.applied > playback.old_volume or playback.muted_before:
            # Yandex volume_set lifts volume-zero mute and keeps the remembered
            # music level; restore both that level and mute after speech.
            playback.raised = True
            await self.call(
                "volume_set",
                playback.entity,
                volume_level=playback.applied,
                deadline=playback.work_deadline,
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

    def volume_unchanged(self, playback: SpeechPlayback, expected: float) -> bool:
        """Require our temporary volume and preserve later human changes."""
        now = self.hass.states.get(playback.entity)
        if not (now and playback.raised and not playback.user_changed_volume):
            return False
        level = now.attributes.get("volume_level")
        muted = now.attributes.get("is_volume_muted", False)
        # A cue's lowering can reach the speaker while its state push is late or
        # lost. Until Home Assistant shows our level, the untouched original
        # level is the one proof that no visible human change happened. A state
        # that is exactly the previous cue's own restore echo is not a human
        # change either, even when an earlier lowering echo was already seen.
        previous = playback.previous_restore
        unseen = (
            playback.restore_unconfirmed_lowering
            and (
                not playback.override_observed
                or (previous is not None and now is previous.owned_state)
            )
            and expected == playback.applied
        )
        return can_restore_volume(level, expected, muted=muted) or (
            unseen and can_restore_volume(level, playback.old_volume, muted=muted)
        )

    async def confirm_restored_volume(self, playback: SpeechPlayback) -> None:
        """Require AISIS device readback within the existing recovery deadline."""
        confirmed = asyncio.Event()

        @callback
        def observe(_event: Event[EventStateChangedData] | None = None) -> None:
            state = self.hass.states.get(playback.entity)
            if (
                state
                and state.state not in ("unknown", "unavailable")
                and can_restore_volume(
                    state.attributes.get("volume_level"),
                    playback.old_volume,
                    muted=state.attributes.get("is_volume_muted", False),
                )
            ):
                confirmed.set()

        unsubscribe = async_track_state_change_event(
            self.hass, [playback.entity], observe
        )
        try:
            observe()
            if not confirmed.is_set():
                await asyncio.wait_for(
                    confirmed.wait(),
                    max(0.0, playback.recovery_deadline - time.monotonic()),
                )
        except TimeoutError as error:
            message = "aisis_volume_recovery_unconfirmed"
            raise ProviderNotReadyError(message) from error
        finally:
            unsubscribe()

    def defer_volume_restore(
        self, playback: SpeechPlayback, *, report_status: bool
    ) -> None:
        """Order recovery after a lowering that ignored cancellation."""
        pending = playback.pending_lowering
        playback.recovery_failed = True
        playback.recovery_reason = "speaker_service_recovery_pending"

        @callback
        def observed(event: Event[EventStateChangedData]) -> None:
            state = event.data.get("new_state")
            if state is None:
                return
            level = state.attributes.get("volume_level")
            muted = state.attributes.get("is_volume_muted", False)
            if muted or not (
                can_restore_volume(level, playback.old_volume, muted=False)
                or can_restore_volume(level, playback.applied, muted=False)
            ):
                playback.user_changed_volume = True
            playback.observe(event)

        unsubscribe = async_track_state_change_event(
            self.hass, [playback.entity], observed
        )

        async def recover() -> None:
            try:
                await asyncio.gather(*pending, return_exceptions=True)
                playback.pending_lowering = ()
                # Let the provider's final state event reach the ownership guard.
                await asyncio.sleep(0)
                playback.recovery_deadline = time.monotonic() + RECOVERY_RESERVE
                await self.restore_volume(playback, report_status=report_status)
            finally:
                unsubscribe()

        def finished(task: asyncio.Task[None]) -> None:
            self.volume_recovery_tasks.discard(task)
            if not task.cancelled():
                task.exception()

        task = asyncio.create_task(
            recover(), name="remote-announcement:volume-recovery"
        )
        self.volume_recovery_tasks.add(task)
        task.add_done_callback(finished)

    async def restore_volume(
        self, playback: SpeechPlayback, *, report_status: bool = True
    ) -> None:
        """Restore volume and mute only while the original guards hold."""
        if playback.restore_unconfirmed_lowering and any(
            not task.done() for task in playback.pending_lowering
        ):
            self.defer_volume_restore(playback, report_status=report_status)
            return
        if not self.volume_unchanged(playback, playback.applied):
            return
        try:
            if playback.verify_volume:
                self.aisis_volume_recovery[playback.entity] = (
                    playback.old_volume,
                    playback.applied,
                )
            elif not self.closing:
                # Yandex reports a volume only when the speaker pushes its state,
                # so the lowered level may still be shown after this restore.
                self.track_restore_echo(playback)
            sent = await self.call(
                "volume_set",
                playback.entity,
                volume_level=playback.old_volume,
                deadline=playback.recovery_deadline,
                guard=lambda: self.volume_unchanged(playback, playback.applied),
            )
            if not sent:
                if playback.verify_volume:
                    self.aisis_volume_recovery.pop(playback.entity, None)
                else:
                    self.clear_restore_echo(playback.entity)
                return
            if playback.verify_volume:
                await self.confirm_restored_volume(playback)
                self.aisis_volume_recovery.pop(playback.entity, None)
            # A human can change volume/mute while the restore service is awaited.
            # Check again immediately before restoring mute.
            restored = self.hass.states.get(playback.entity)
            if (
                playback.muted_before
                and restored
                and can_restore_volume(
                    restored.attributes.get("volume_level"),
                    playback.old_volume,
                    muted=restored.attributes.get("is_volume_muted", False),
                )
            ):
                await self.call(
                    "volume_mute",
                    playback.entity,
                    is_volume_muted=True,
                    deadline=playback.recovery_deadline,
                    guard=lambda: self.volume_unchanged(playback, playback.old_volume),
                )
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
        if self.services.pending or self.volume_recovery_tasks:
            message = "speaker_service_recovery_pending"
            raise ProviderNotReadyError(message)
        clip = self.cache.get(target)
        if clip is None:
            message = "cache_not_ready"
            raise ProviderNotReadyError(message)
        backend, entity = self.speaker()
        await self.await_restore_echo(entity, STATE_ECHO_SECONDS)
        if not self.is_current(target, generation):
            return
        if self.speaker() != (backend, entity):
            message = "speaker_changed_during_echo_wait"
            raise ProviderNotReadyError(message)
        if backend == "yandex":
            payload = self.yandex_command(clip)
        elif not self.aisis_ready():
            message = "needs_aisis_cache_install"
            raise ProviderNotReadyError(message)
        playback = self.playback(backend, entity)
        unsubscribe = async_track_state_change_event(
            self.hass, [entity], playback.observe
        )
        try:
            await self.prepare_playback(playback)
            if not self.is_current(target, generation):
                self.update("superseded", target=target)
                return
            if backend == "yandex":
                sent = await self.services.call(
                    ("yandex_station", "send_command"),
                    {"entity_id": entity, **payload},
                    deadline=playback.work_deadline,
                    guard=lambda: self.is_current(target, generation),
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
                    guard=lambda: self.is_current(target, generation),
                )
            if not sent:
                self.update("superseded", target=target)
                return
            dispatch_ms = round((time.monotonic() - playback.started) * 1000)
            await self.wait_for_completion(backend, playback, clip, target, dispatch_ms)
        finally:
            unsubscribe()
            await self.restore_playback(playback)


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
