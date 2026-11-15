"""Installation-bound buttons that invoke only the two guarded Kodi scripts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.button import ButtonEntity
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event

if TYPE_CHECKING:
    from homeassistant.core import Event, HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback
    from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from .guard import TARGETS


class KodiScriptButton(ButtonEntity):
    """Forward a deliberate press to one fixed script without changing power here."""

    _attr_should_poll = False

    def __init__(self, descriptor: dict[str, str]) -> None:
        """Keep the server-derived installation identity and fixed script target."""
        self.entity_id = descriptor["entity_id"]
        self._attr_unique_id = descriptor["entity_id"]
        self._attr_name = descriptor["name"]
        self._script_id = descriptor["script_id"]
        self._attr_extra_state_attributes = {
            "kodi_media_script": self._script_id,
            "kodi_media_installation": descriptor["installation"],
        }

    @property
    def available(self) -> bool:
        """Report availability only when the corresponding guarded script exists."""
        state = self.hass.states.get(self._script_id)
        return state is not None and state.state != STATE_UNAVAILABLE

    async def async_added_to_hass(self) -> None:
        """Publish availability changes without polling or executing the script."""
        await super().async_added_to_hass()

        @callback
        def changed(_event: Event[Any]) -> None:
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(self.hass, [self._script_id], changed)
        )

    async def async_press(self) -> None:
        """Invoke the exact script through HA with the original user context."""
        await self.hass.services.async_call(
            "script",
            "turn_on",
            {ATTR_ENTITY_ID: self._script_id},
            blocking=True,
            context=self._context,
        )


async def async_setup_platform(
    _hass: HomeAssistant,
    _config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Add only the two descriptors supplied by this integration's setup."""
    if not discovery_info:
        return
    descriptors = discovery_info["exports"]
    if {row["script_id"] for row in descriptors} != {row[0] for row in TARGETS}:
        return
    async_add_entities([KodiScriptButton(row) for row in descriptors])
