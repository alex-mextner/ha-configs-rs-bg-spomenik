"""Home Assistant bindings for the independent display/player power pairs."""
from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .const import CONF_TV_ANDROIDTV_ENTITY_ID
from .power_pair import PowerEndpoint, PowerPair

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def observed_boolean(hass, entity_id: str, *, max_age: float | None = None) -> bool | None:
    """Accept live HA State observations, never unavailable or restored cache.

    Use the in-memory last_reported property. HA 2026.9 caches REST state JSON,
    which can show the initial timestamp even as unchanged successful polls
    refresh this property. Both polling integrations clear failed observations.
    """
    state = hass.states.get(entity_id)
    if state is None or state.attributes.get("restored") or state.state not in ("on", "off"):
        return None
    if max_age is not None and (dt_util.utcnow() - state.last_reported).total_seconds() > max_age:
        return None
    return state.state == "on"


async def async_guarded_wake(
    runtime,
    pair: PowerPair | None,
    expected_revision: str,
    *,
    on_accepted: Callable[[], Awaitable[None]] | None = None,
) -> str:
    """Preserve physical-power safety before accepting a queued wake."""
    if pair is None:
        raise HomeAssistantError("Power synchronization is not ready")
    if pair.endpoints["display"].read() is False and not runtime.available:
        raise HomeAssistantError(f"IR transmitter {runtime.remote_entity_id} is unavailable")
    if on_accepted is not None:
        return await pair.wake_if_current(expected_revision, on_accepted=on_accepted)
    return await pair.wake_if_current(expected_revision)


def install_power_pairs(runtime, projector, television=None) -> None:
    """Register after platforms are created; perform no power I/O during setup."""
    hass = runtime.hass
    entry = runtime.entry

    def watch(pair, entity_ids):
        @callback
        def changed(_event):
            pair.observe()
        if entity_ids:
            entry.async_on_unload(async_track_state_change_event(hass, entity_ids, changed))

        async def start(_hass):
            pair.start()
        entry.async_on_unload(async_at_started(hass, start))
        runtime.power_pairs.append(pair)

    def notify(entity):
        @callback
        def changed():
            if entity.hass is not None and entity.entity_id is not None:
                entity.async_write_ha_state()
        return changed

    async def kodi_power(target):
        await hass.services.async_call(
            "rest_command", "host_kodi_start" if target else "host_kodi_stop",
            {}, blocking=True,
        )

    # This comes from the authenticated host bridge's actual systemd/process
    # status. Kodi JSON-RPC becoming unavailable is not evidence that it exited.
    kodi_status = "sensor.kodi_service_state"
    projector_pair = PowerPair(
        "Projector / Kodi",
        PowerEndpoint(
            lambda: observed_boolean(hass, runtime.projector_power_entity_id, max_age=12),
            runtime.async_projector_power,
        ),
        PowerEndpoint(
            lambda: observed_boolean(hass, kodi_status, max_age=20),
            kodi_power,
        ),
        changed=notify(projector),
        create_task=hass.async_create_task,
    )
    runtime.projector_power_pair = projector_pair
    watch(projector_pair, [runtime.projector_power_entity_id, kodi_status])

    if television is None:
        return
    android_id = entry.data.get(CONF_TV_ANDROIDTV_ENTITY_ID)
    if not android_id:
        return

    async def android_power(target):
        await hass.services.async_call(
            "media_player", "turn_on" if target else "turn_off",
            {"entity_id": android_id}, blocking=True,
        )

    television_pair = PowerPair(
        "Samsung / Chromecast",
        PowerEndpoint(
            lambda: television.coordinator.data,
            television._async_power,
            allow_unknown_command=True,  # Samsung has verified discrete ON/OFF.
        ),
        PowerEndpoint(
            lambda: observed_boolean(hass, android_id), android_power,
        ),
        changed=notify(television),
        create_task=hass.async_create_task,
    )
    runtime.tv_power_pair = television_pair
    entry.async_on_unload(television.coordinator.async_add_listener(television_pair.observe))
    watch(television_pair, [android_id])
