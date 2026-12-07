# Copyright (C) 2026 alex-mextner
"""Read-only catalog and queue status for the vacuum dashboard."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import SensorEntity

from . import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback


async def async_setup_platform(
    hass: HomeAssistant,
    _config: dict[str, Any],
    async_add_entities: AddEntitiesCallback,
    _discovery_info: dict[str, Any] | None = None,
) -> None:
    """Create one event-driven status entity for the configured router."""
    async_add_entities([VacuumVoiceSensor(hass.data[DOMAIN])])


class VacuumVoiceSensor(SensorEntity):
    """Show honest unavailable/configured state rather than placeholder robots."""

    _attr_name = "Vacuum Voice"
    _attr_unique_id = "vacuum_voice"
    _attr_should_poll = False
    _attr_icon = "mdi:robot-vacuum"
    _unrecorded_attributes = frozenset({"robots", "queue", "last_voice_request"})

    def __init__(self, router: Any) -> None:
        """Bind the event-driven router snapshot."""
        self.router = router
        self.entity_id = "sensor.vacuum_voice"

    @property
    def native_value(self) -> str:
        """Return queue lifecycle separately from current robot readiness."""
        return self.router.engine.status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Publish metadata required for plan previews and map selection."""
        return self.router.snapshot()

    async def async_added_to_hass(self) -> None:
        """Update only when relevant HA/robot events arrive."""
        await super().async_added_to_hass()
        self.router.listeners.add(self.async_write_ha_state)
        self.async_on_remove(
            lambda: self.router.listeners.discard(self.async_write_ha_state)
        )
