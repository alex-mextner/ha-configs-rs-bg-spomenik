"""Separate local appliances using the EKF infrared remote."""
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, SupportsResponse

from homeassistant.helpers import config_validation as cv, service
from homeassistant.helpers.start import async_at_started
from .const import DOMAIN
from .runtime import ApplianceRuntime
from .ir_receiver import register_probe_service
from .receiver import ReceiverRouter
from .keyboard import async_register_commands
from .keyboard_setup import resolved_host_config, async_start_keyboard, async_stop_keyboard

PLATFORMS = [Platform.CLIMATE, Platform.MEDIA_PLAYER, Platform.BUTTON, Platform.EVENT, Platform.SWITCH, Platform.SELECT]


async def async_setup(hass: HomeAssistant, _config) -> bool:
    """Register guarded wake only for this integration's media entities."""
    service.async_register_platform_entity_service(
        hass, DOMAIN, "wake_if_current", entity_domain=Platform.MEDIA_PLAYER,
        schema={
            vol.Required("expected_revision"): vol.All(
                cv.string, vol.Length(min=1, max=80)
            ),
            vol.Optional("route_focus"): cv.boolean,
        },
        func="async_wake_if_current",
        supports_response=SupportsResponse.OPTIONAL,
    )
    service.async_register_platform_entity_service(
        hass, DOMAIN, "read_power_readiness", entity_domain=Platform.MEDIA_PLAYER,
        schema={
            vol.Optional("expected_revision"): vol.All(
                cv.string, vol.Length(min=1, max=80)
            )
        },
        func="async_read_power_readiness",
        supports_response=SupportsResponse.ONLY,
    )
    async_register_commands(hass)
    hass.data.setdefault(DOMAIN, {})["keyboard_host"] = resolved_host_config(_config)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Build runtime and entities without transmitting anything."""
    entry.runtime_data = ApplianceRuntime(hass, entry)
    entry.runtime_data.receiver = ReceiverRouter(entry.runtime_data)
    await entry.runtime_data.receiver.async_load()
    register_probe_service(hass)
    entry.async_on_unload(async_at_started(hass, entry.runtime_data.receiver.async_start))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def start_keyboard(_hass):
        await async_start_keyboard(hass, entry)

    entry.async_on_unload(async_at_started(hass, start_keyboard))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Remove entities; unloading must not change appliance power."""
    await async_stop_keyboard(hass, entry)
    for pair in entry.runtime_data.power_pairs:
        await pair.close()
    await entry.runtime_data.receiver.async_close()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
