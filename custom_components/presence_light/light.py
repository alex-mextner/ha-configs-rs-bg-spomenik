"""YAML light facade with one policy owner for a remote dimmable actuator."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components.light import (
    LIGHT_TURN_OFF_SCHEMA,
    LIGHT_TURN_ON_SCHEMA,
    ColorMode,
    LightEntity,
    LightEntityFeature,
    brightness_supported,
    color_temp_supported,
    preprocess_turn_on_alternatives,
)
from homeassistant.components.light import (
    PLATFORM_SCHEMA as LIGHT_PLATFORM_SCHEMA,
)
from homeassistant.const import EVENT_CALL_SERVICE, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Context, CoreState, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.target import (
    TargetSelection,
    async_extract_referenced_entity_ids,
)
from homeassistant.util import dt as dt_util
from homeassistant.util import json as json_util
from homeassistant.util.file import WriteError

from .controller import Controller, ControllerStoppedError
from .policy import Command, Config, Policy, Profile

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import Event, HomeAssistant, State
    from homeassistant.helpers.entity_platform import AddEntitiesCallback
    from homeassistant.helpers.typing import ConfigType

DOMAIN = "presence_light"
CONTEXT_RETENTION_SECONDS = 120
MAX_OWN_CONTEXTS = 128
_LOGGER = logging.getLogger(__name__)
_RAW_SERVICE_SCHEMAS = {
    "turn_on": cv.make_entity_service_schema(LIGHT_TURN_ON_SCHEMA),
    "toggle": cv.make_entity_service_schema(LIGHT_TURN_ON_SCHEMA),
    "turn_off": cv.make_entity_service_schema(LIGHT_TURN_OFF_SCHEMA),
}


def _minute(value: Any) -> int:
    parsed = cv.time(value)
    if parsed.second or parsed.microsecond:
        message = "Use HH:MM profile start times"
        raise vol.Invalid(message)
    return parsed.hour * 60 + parsed.minute


_FIELDS = {
    vol.Required("unique_id"): cv.slug,
    vol.Optional("name", default="Presence Light"): cv.string,
    vol.Required("actuator"): cv.entity_domain("light"),
    vol.Required("occupancy"): cv.entity_domain("binary_sensor"),
    vol.Required("health"): cv.entity_domain("binary_sensor"),
    vol.Optional("approach"): cv.entity_domain("binary_sensor"),
    vol.Optional("enabled", default=False): cv.boolean,
    vol.Optional("vacancy_seconds", default=15): vol.All(
        vol.Coerce(float), vol.Range(min=1, max=600)
    ),
    vol.Optional("fade_seconds", default=1800): vol.All(
        vol.Coerce(float), vol.Range(min=10, max=86400)
    ),
    vol.Optional("step_seconds", default=10): vol.All(
        vol.Coerce(float), vol.Range(min=1, max=60)
    ),
    vol.Optional("minimum_off_seconds", default=300): vol.All(
        vol.Coerce(float), vol.Range(min=300, max=86400)
    ),
    vol.Optional("fade_floor", default=1): vol.All(
        vol.Coerce(int), vol.Range(min=1, max=255)
    ),
    vol.Optional("approach_floor", default=26): vol.All(
        vol.Coerce(int), vol.Range(min=1, max=255)
    ),
}
for _name, _start, _percent, _kelvin in (
    ("day", "06:00", 70, 4000),
    ("evening", "20:00", 20, 2700),
    ("night", "23:00", 5, 0),
):
    _FIELDS[vol.Optional(f"{_name}_start", default=_start)] = _minute
    _FIELDS[vol.Optional(f"{_name}_brightness_pct", default=_percent)] = vol.All(
        vol.Coerce(float), vol.Range(min=0.1, max=100)
    )
    _FIELDS[vol.Optional(f"{_name}_kelvin", default=_kelvin)] = vol.All(
        vol.Coerce(int), vol.Range(min=0, max=10000)
    )
PLATFORM_SCHEMA = LIGHT_PLATFORM_SCHEMA.extend(_FIELDS)


def policy_config(config: ConfigType) -> Config:
    """Translate validated YAML settings into the pure policy config."""
    numeric = (
        "vacancy_seconds",
        "fade_seconds",
        "step_seconds",
        "minimum_off_seconds",
        "fade_floor",
        "approach_floor",
        "day_start",
        "evening_start",
        "night_start",
    )
    values = {key: config[key] for key in numeric}
    for name in ("day", "evening", "night"):
        level = max(1, int(config[f"{name}_brightness_pct"] * 255 / 100 + 0.5))
        values[name] = Profile(level, config[f"{name}_kelvin"])
    return Config(**values)


class ManualStateStore(Store[dict[str, Any]]):
    """Expose storage failures while preserving unreadable manual-state files."""

    async def async_load(self) -> dict[str, Any] | None:
        """Refuse corrupt JSON before HA's Store can replace it with empty state."""
        await self.hass.async_add_executor_job(json_util.load_json, self.path)
        return await super().async_load()

    async def async_save(self, data: dict[str, Any]) -> None:
        """Write the manual state, including during the bounded shutdown flush."""
        await super().async_save(data)
        if self.hass.state is CoreState.stopping:
            await self._async_handle_write_data()

    async def _async_write_data(self, data: dict[str, Any]) -> None:
        """Propagate errors that HA 2026.9 Store otherwise catches and logs."""
        try:
            await super()._async_write_data(data)
        except (json_util.SerializationError, WriteError) as error:
            message = "Unable to write presence-light manual state"
            raise HomeAssistantError(message) from error


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: dict[str, Any] | None = None,
) -> None:
    """Register one facade for a distinct physical actuator."""
    del discovery_info
    owners = hass.data.setdefault(DOMAIN, {})
    actuator = config["actuator"]
    if actuator in owners or any(
        item.unique_id == config["unique_id"] for item in owners.values()
    ):
        message = "Presence lights require distinct actuators and unique IDs"
        raise ValueError(message)
    entity = PresenceLight(hass, config, policy_config(config))
    owners[actuator] = entity
    async_add_entities([entity])


class PresenceLight(LightEntity):
    """Virtual controller remains callable while its physical bulb is unknown."""

    _attr_should_poll = False
    _attr_supported_features = LightEntityFeature(0)

    def __init__(self, hass: HomeAssistant, config: ConfigType, policy: Config) -> None:
        """Bind explicit actuator and sensor identities without issuing commands."""
        self.hass = hass
        self.config = config
        self.actuator = config["actuator"]
        self._attr_name = config["name"]
        self._attr_unique_id = config["unique_id"]
        self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        self._attr_color_mode = ColorMode.BRIGHTNESS
        self._attr_is_on = None
        self._ready = False
        self._binding_error = None
        self._load_error = None
        self._has_restored = False
        self._own_contexts = {}
        self.store = ManualStateStore(
            hass, 1, f"{DOMAIN}.{self.unique_id}", private=True, atomic_writes=True
        )
        self.controller = Controller(
            Policy(policy), self._send, self._persist, self._clock, self._changed
        )

    @staticmethod
    def _clock() -> tuple[float, float, int]:
        local = dt_util.now()
        return time.monotonic(), time.time(), local.hour * 60 + local.minute

    @property
    def available(self) -> bool:
        """Return whether the facade accepts explicit manual requests."""
        return self.config["enabled"] and self._ready and self._binding_error is None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose policy state and actionable controller diagnostics."""
        policy = self.controller.policy
        return {
            "actuator": self.actuator,
            "actuator_available": policy.light_on is not None,
            "color_temperature_supported": self.color_mode == ColorMode.COLOR_TEMP,
            "controller_mode": policy.mode if self.config["enabled"] else "disabled",
            "manual_off_active": policy.suppressed,
            "manual_off_until": policy.deadline_wall if policy.suppressed else None,
            "original_visit_finished": policy.original_visit_done,
            "manual_hold": policy.manual_hold,
            "binding_error": self._binding_error,
            "storage_error": self.controller.storage_error or self._load_error,
            "transport_error": self.controller.transport_error,
        }

    async def async_added_to_hass(self) -> None:
        """Restore manual intent and subscribe to HA inputs."""
        await super().async_added_to_hass()
        self._ready = False
        owners = self.hass.data.setdefault(DOMAIN, {})
        owner = owners.get(self.actuator)
        if (owner is not None and owner is not self) or any(
            other is not self and other.unique_id == self.unique_id
            for other in owners.values()
        ):
            self._binding_error = (
                "Actuator or unique ID already has a presence controller"
            )
            return
        owners[self.actuator] = self
        self._binding_error = None
        if not self.config["enabled"]:
            return
        entry = er.async_get(self.hass).async_get(self.actuator)
        facades = self.hass.data[DOMAIN].values()
        recursive = self.actuator == self.entity_id or any(
            other.entity_id == self.actuator for other in facades
        )
        if recursive or (entry and entry.platform == DOMAIN):
            self._binding_error = "An actuator cannot be another presence-light facade"
            return
        if not self._has_restored:
            try:
                saved = await self.store.async_load()
                now, wall, _ = self._clock()
                self.controller.policy.restore(saved, now, wall)
            except Exception as error:
                self._load_error = str(error)
                self.controller.storage_error = self._load_error
                _LOGGER.exception(
                    "Cannot restore presence-light state for %s", self.unique_id
                )
            self._has_restored = True
        # HA reuses this entity object after a registry rename. Preserve current
        # manual intent, including any write that failed before removal.
        self.controller.reopen()
        inputs = [self.actuator, self.config["occupancy"], self.config["health"]]
        if "approach" in self.config:
            inputs.append(self.config["approach"])
        self.async_on_remove(
            async_track_state_change_event(self.hass, inputs, self._on_state)
        )
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_CALL_SERVICE, self._on_service)
        )
        self.async_on_remove(
            async_track_time_interval(self.hass, self._on_tick, timedelta(seconds=1))
        )
        self.async_on_remove(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._stopping)
        )
        self._ready = True
        self._sync_light(self.hass.states.get(self.actuator))
        self._sync_inputs()

    async def async_will_remove_from_hass(self) -> None:
        """Detach callbacks and persist pending manual intent."""
        self._ready = False
        await self.controller.close()
        owners = self.hass.data.get(DOMAIN, {})
        if owners.get(self.actuator) is self:
            owners.pop(self.actuator)
        await super().async_will_remove_from_hass()

    async def _stopping(self, _event: Event) -> None:
        self._ready = False
        await self.controller.close()

    @callback
    def _changed(self) -> None:
        if self._ready:
            self.async_write_ha_state()

    async def _persist(self, data: dict[str, Any]) -> None:
        if self._load_error is not None:
            message = (
                "Stored manual state could not be read; automatic control is paused"
            )
            raise HomeAssistantError(message)
        await self.store.async_save(data)

    @callback
    def _binary(self, entity_id: str) -> bool | None:
        state = self.hass.states.get(entity_id)
        if state is None or state.attributes.get("restored"):
            return None
        return {"on": True, "off": False}.get(state.state)

    @callback
    def _sync_inputs(self) -> None:
        occupied = self._binary(self.config["occupancy"])
        if self._binary(self.config["health"]) is not True:
            occupied = None
        self.controller.presence(occupied=occupied)
        if "approach" in self.config:
            self.controller.approach(active=self._binary(self.config["approach"]))

    @callback
    def _on_tick(self, _now: datetime) -> None:
        if not self._ready:
            return
        self._sync_inputs()
        self.controller.tick()

    @callback
    def _sync_light(self, state: State | None) -> None:
        valid = (
            state is not None
            and state.state in ("on", "off")
            and not state.attributes.get("restored")
        )
        if valid and not brightness_supported(
            state.attributes.get("supported_color_modes")
        ):
            self._binding_error = "The actuator must support dimming"
            valid = False
        if not valid:
            self._attr_is_on = None
            self.controller.light(on=None, brightness=None)
            return
        if self._binding_error == "The actuator must support dimming":
            self._binding_error = None
        self._attr_is_on = state.state == "on"
        self._attr_brightness = (
            state.attributes.get("brightness") if self._attr_is_on else 0
        )
        supports_temperature = color_temp_supported(
            state.attributes.get("supported_color_modes")
        )
        mode = ColorMode.COLOR_TEMP if supports_temperature else ColorMode.BRIGHTNESS
        self._attr_supported_color_modes = {mode}
        self._attr_color_mode = mode
        self._attr_color_temp_kelvin = state.attributes.get("color_temp_kelvin")
        self._attr_min_color_temp_kelvin = state.attributes.get(
            "min_color_temp_kelvin", 2000
        )
        self._attr_max_color_temp_kelvin = state.attributes.get(
            "max_color_temp_kelvin", 6500
        )
        self.controller.light(
            on=self._attr_is_on,
            brightness=self._attr_brightness,
            kelvin=self._attr_color_temp_kelvin,
        )

    @callback
    def _on_state(self, event: Event) -> None:
        if not self._ready:
            return
        if event.data["entity_id"] != self.actuator:
            self._sync_inputs()
            return
        state = event.data.get("new_state")
        # Device feedback cannot establish manual intent. Contextless reports
        # often update brightness before color temperature. Explicit facade or
        # observed HA service requests remain authoritative during that interval.
        self._sync_light(state)

    @callback
    def _on_service(self, event: Event) -> None:
        if (
            not self._ready
            or event.data.get("domain") != "light"
            or event.context.id in self._own_contexts
        ):
            return
        service = event.data.get("service")
        schema = _RAW_SERVICE_SCHEMAS.get(service)
        if schema is None:
            return
        try:
            data = schema(event.data.get("service_data") or {})
        except vol.Invalid:
            return
        if data.get("entity_id") != "all":
            selected = async_extract_referenced_entity_ids(
                self.hass, TargetSelection(data)
            )
            if (
                self.actuator
                not in selected.referenced | selected.indirectly_referenced
            ):
                return
        turn_off = service == "turn_off" or (
            service == "toggle" and self.controller.policy.light_on is True
        )
        if not turn_off:
            self._normalize_raw_on(data)
        if event.context.user_id:
            self.hass.async_create_task(
                self._authorized_raw_request(
                    user_id=event.context.user_id, data=data, turn_off=turn_off
                )
            )
        else:
            self._apply_raw_request(data=data, turn_off=turn_off)

    @callback
    def _normalize_raw_on(self, data: dict[str, Any]) -> None:
        """Resolve valid relative brightness before any authorization await."""
        if "brightness_step" in data or "brightness_step_pct" in data:
            policy = self.controller.policy
            level = policy.brightness if policy.light_on and policy.brightness else 0
            if "brightness_step" in data:
                level += data.pop("brightness_step")
            else:
                percent = round(level / 255 * 100)
                level = round((percent + data.pop("brightness_step_pct")) / 100 * 255)
            data["brightness"] = max(0, min(255, level))
        # Reuse HA's percentage rounding and named-profile normalization.
        preprocess_turn_on_alternatives(self.hass, data)

    async def _authorized_raw_request(
        self, user_id: str, data: dict[str, Any], *, turn_off: bool
    ) -> None:
        user = await self.hass.auth.async_get_user(user_id)
        if (
            self._ready
            and user is not None
            and user.permissions.check_entity(self.actuator, POLICY_CONTROL)
        ):
            self._apply_raw_request(data=data, turn_off=turn_off)

    @callback
    def _apply_raw_request(self, data: dict[str, Any], *, turn_off: bool) -> None:
        if turn_off or data.get("brightness") == 0:
            self.controller.manual_off()
        else:
            self.controller.manual_on(
                data.get("brightness"), data.get("color_temp_kelvin")
            )

    async def _flush_request(self) -> None:
        try:
            await self.controller.flush()
        except ControllerStoppedError as error:
            raise HomeAssistantError(str(error)) from error

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Record manual off even when the physical bulb is already off."""
        if not self.available:
            message = "Presence-light controller is disabled or has an invalid binding"
            raise HomeAssistantError(message)
        self.controller.manual_off()
        await self._flush_request()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Record explicit brightness and color intent through the facade."""
        if not self.available:
            message = "Presence-light controller is disabled or has an invalid binding"
            raise HomeAssistantError(message)
        if kwargs.get("brightness") == 0:
            await self.async_turn_off()
            return
        self.controller.manual_on(
            kwargs.get("brightness"), kwargs.get("color_temp_kelvin")
        )
        await self._flush_request()

    async def _send(self, command: Command) -> Command:
        if (
            not self.available
            or command.generation != self.controller.policy.generation
        ):
            message = "Command invalidated before transport"
            raise HomeAssistantError(message)
        state = self.hass.states.get(self.actuator)
        if state is None or state.state not in ("on", "off"):
            message = "Actuator is not available"
            raise HomeAssistantError(message)
        if not brightness_supported(state.attributes.get("supported_color_modes")):
            message = "Actuator does not support dimming"
            raise HomeAssistantError(message)
        data = {"entity_id": self.actuator}
        if command.on and command.brightness is not None:
            data["brightness"] = max(1, min(255, command.brightness))
        if (
            command.on
            and command.kelvin is not None
            and color_temp_supported(state.attributes.get("supported_color_modes"))
        ):
            minimum = state.attributes.get("min_color_temp_kelvin", 2000)
            maximum = state.attributes.get("max_color_temp_kelvin", 6500)
            data["color_temp_kelvin"] = max(
                minimum, min(maximum, command.kelvin or minimum)
            )
        if (
            state.attributes.get("supported_features", 0)
            & LightEntityFeature.TRANSITION
        ):
            data["transition"] = {"entry": 2, "vacancy_off": 1}.get(command.reason, 0)
        context = Context(parent_id=self._context.id if self._context else None)
        now = time.monotonic()
        self._own_contexts = {
            key: stamp
            for key, stamp in self._own_contexts.items()
            if now - stamp <= CONTEXT_RETENTION_SECONDS
        }
        self._own_contexts[context.id] = now
        while len(self._own_contexts) > MAX_OWN_CONTEXTS:
            self._own_contexts.pop(next(iter(self._own_contexts)))
        async with asyncio.timeout(30):
            await self.hass.services.async_call(
                "light",
                "turn_on" if command.on else "turn_off",
                data,
                blocking=True,
                context=context,
            )
        return replace(
            command,
            brightness=data.get("brightness"),
            kelvin=data.get("color_temp_kelvin"),
        )
