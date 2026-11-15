"""Admin-only Kodi export setup using live Home Assistant config entries."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import discovery
from homeassistant.helpers.entityfilter import FILTER_SCHEMA
from homeassistant.helpers.service import async_register_admin_service

from .guard import DOMAIN, ControlError, ExposureControl

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, ServiceCall
    from homeassistant.helpers.typing import ConfigType

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional(DOMAIN, default={}): vol.Schema(
            {
                vol.Optional("smart_home_entry_id"): cv.string,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)
CONTEXT_SCHEMA = vol.Schema(
    {
        vol.Required("smart_home_entry_id"): cv.string,
        vol.Required("station_entry_id"): cv.string,
    }
)
EXPOSE_SCHEMA = CONTEXT_SCHEMA.extend(
    {
        vol.Required("expected_revision"): vol.All(
            cv.string, vol.Match(r"^[0-9a-f]{64}$")
        ),
    }
)


def require_user_context(call: ServiceCall) -> None:
    """Disallow anonymous/system calls in addition to HA's admin-user check."""
    if not call.context.user_id:
        raise Unauthorized


def register_services(hass: HomeAssistant, control: ExposureControl) -> None:
    """Register only admin-only response services, with fixed mutation scope."""

    async def context(call: ServiceCall) -> dict[str, Any]:
        require_user_context(call)
        try:
            return control.context(
                call.data["smart_home_entry_id"], call.data["station_entry_id"]
            )
        except ControlError as error:
            return {"ok": False, "error": str(error)}

    async def expose(call: ServiceCall) -> dict[str, Any]:
        require_user_context(call)
        try:
            return control.expose(
                call.data["smart_home_entry_id"],
                call.data["station_entry_id"],
                call.data["expected_revision"],
            )
        except ControlError as error:
            return {"ok": False, "error": str(error)}

    async_register_admin_service(
        hass,
        DOMAIN,
        "context",
        context,
        schema=CONTEXT_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "expose",
        expose,
        schema=EXPOSE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )


def native_alias_exposed(
    hass: HomeAssistant, entry: ConfigEntry, entity_id: str
) -> bool:
    """Require active native filtering and current options to include one alias."""
    if entry.state is not ConfigEntryState.LOADED:
        return False
    component = hass.data.get("yandex_smart_home")
    try:
        native = component.get_entry_data(entry)
    except (AttributeError, KeyError):
        return False
    if native.entry is not entry or not native.should_expose(entity_id):
        return False
    source = entry.options.get("filter_source", "config_entry")
    if source == "label":
        return True
    entity_filter = (
        component.get_entity_filter_from_yaml()
        if source == "yaml"
        else FILTER_SCHEMA(entry.options.get("filter", {}))
    )
    return (
        entity_filter is not None
        and not entity_filter.empty_filter
        and entity_filter(entity_id)
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Create fixed script aliases and the administrative compare-and-set service."""
    chosen = config.get(DOMAIN, {}).get("smart_home_entry_id")
    entries = [
        entry
        for entry in hass.config_entries.async_entries("yandex_smart_home")
        if entry.disabled_by is None and (chosen is None or entry.entry_id == chosen)
    ]
    if len(entries) != 1:
        _LOGGER.error(
            "Kodi aliases require exactly one selected Yandex Smart Home entry"
        )
        return False
    control = ExposureControl(
        hass.config_entries.async_get_entry,
        hass.config_entries.async_update_entry,
        hass.states.get,
        config.get("yandex_station", {}),
        entries[0].entry_id,
    )
    control.is_exposed = lambda entry, entity_id: native_alias_exposed(
        hass, entry, entity_id
    )
    try:
        binding = control.binding(entries[0].entry_id)
    except ControlError as error:
        _LOGGER.warning("Kodi aliases unavailable: %s", error)
        return False
    hass.data[DOMAIN] = control
    await discovery.async_load_platform(
        hass, Platform.BUTTON, DOMAIN, {"exports": binding["exports"]}, config
    )
    register_services(hass, control)
    return True
