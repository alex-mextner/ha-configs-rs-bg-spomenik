"""Sensor for the last RuTracker.org search results."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from .const import DOMAIN, SIGNAL_RESULTS_UPDATED


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up the RuTracker.org results sensor."""
    async_add_entities([RuTrackerResultsSensor(hass)])


class RuTrackerResultsSensor(SensorEntity):
    """Expose the last search result set."""

    _attr_name = "RuTracker.org search results"
    _attr_unique_id = "rutracker_transmission_search_results"
    _attr_icon = "mdi:movie-search"

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._attr_native_value = 0
        self._attr_extra_state_attributes = {
            "query": "",
            "source": "",
            "status": "idle",
            "message": "",
            "progress_current": 0,
            "progress_total": 0,
            "selected_result_id": "",
            "results": [],
            "alternatives": [],
            "error_code": "",
            "disabled": [],
            "notes": [],
        }

    async def async_added_to_hass(self) -> None:
        """Subscribe to result updates."""
        self.async_on_remove(
            async_dispatcher_connect(
                self._hass, SIGNAL_RESULTS_UPDATED, self._handle_update
            )
        )
        self._handle_update()

    @callback
    def _handle_update(self) -> None:
        runtime = self._hass.data.get(DOMAIN, {})
        payload = runtime.get("last_response", {})
        results = payload.get("results", [])
        self._attr_native_value = len(results)
        self._attr_extra_state_attributes = {
            "query": payload.get("query", ""),
            "source": payload.get("source", ""),
            "searched_at": payload.get("searched_at"),
            "status": payload.get("status", "idle"),
            "message": payload.get("message", ""),
            "progress_current": payload.get("progress_current", 0),
            "progress_total": payload.get("progress_total", 0),
            "selected_result_id": payload.get("selected_result_id", ""),
            "results": results,
            "alternatives": payload.get("alternatives", []),
            "quality_filter": payload.get(
                "quality_filter", "1080p, до 10 ГБ за всю раздачу"
            ),
            "error_code": payload.get("error_code", ""),
            "partial_results": payload.get("partial_results") is True,
            "media_type": payload.get("media_type", ""),
            "disabled": [
                item
                for item in results + payload.get("alternatives", [])
                if not item.get("downloadable")
            ],
            "notes": payload.get("notes", []),
        }
        self.async_write_ha_state()
