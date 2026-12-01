# Copyright (C) 2026 alex-mextner
# Native HA uses IsolatedAsyncioTestCase; unittest assertions remain active under -O.
"""Run the phone power contract against real Home Assistant message machinery."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
import time
import traceback
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from homeassistant import bootstrap, config_entries, loader
from homeassistant.components.websocket_api import commands
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import service
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.json import ExtendedJSONEncoder
from homeassistant.helpers.template import Template

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_youtube_cast_power as power  # noqa: E402 - standalone discovery


class Connection:
    """Capture actual serialized HA responses without a real network listener."""

    def __init__(self) -> None:
        self.user = SimpleNamespace(is_admin=True)
        self.logger = logging.getLogger("phone-native-contract")
        self.subscriptions = {}
        self.messages = []
        self.exceptions = []
        self.updated = asyncio.Event()

    def context(self, _message) -> Context:
        return Context()

    def send_message(self, message) -> None:
        value = json.loads(message) if isinstance(message, str) else message
        self.messages.append(json.loads(json.dumps(value, cls=ExtendedJSONEncoder)))
        self.updated.set()

    def send_result(self, identity, result=None) -> None:
        self.send_message(
            {"id": identity, "type": "result", "success": True, "result": result}
        )

    def send_error(self, identity, code, message, **_options: Any) -> None:
        self.send_message(
            {
                "id": identity,
                "type": "result",
                "success": False,
                "error": {"code": code, "message": message},
            }
        )

    def async_handle_exception(self, message, error) -> None:
        self.exceptions.append("".join(traceback.format_exception(error)))
        self.send_error(message["id"], "unexpected", type(error).__name__)

    async def wait_for(self, identity: int) -> None:
        async with asyncio.timeout(5):
            while not any(
                row.get("id") == identity and row.get("type") == "result"
                for row in self.messages
            ):
                self.updated.clear()
                await self.updated.wait()


class Projector(Entity):
    """Fake the appliance only; HA entity services supply and publish context."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.entity_id = power.PROJECTOR
        self._attr_state = "off"
        self._attr_extra_state_attributes = {
            "power_intent_revision": "before",
            "last_power_intent": False,
            "power_sync_target": None,
            "power_sync_error": None,
        }

    async def async_wake_if_current(self, expected_revision: str) -> None:
        if (
            self._attr_extra_state_attributes["power_intent_revision"]
            != expected_revision
        ):
            message = "fixture revision changed"
            raise AssertionError(message)
        self._attr_state = "playing"
        self._attr_extra_state_attributes = {
            "power_intent_revision": "accepted",
            "last_power_intent": True,
            "power_sync_target": None,
            "power_sync_error": None,
        }
        self.async_write_ha_state()
        self.hass.states.async_set("binary_sensor.projector_hdmi_connected", "on")
        self.hass.states.async_set("sensor.kodi_service_state", "on")


class RecordedSocket:
    """Feed real HA messages to the synchronous host client without live HA."""

    def __init__(self, messages) -> None:
        self.messages = deque(
            [{"type": "auth_required"}, {"type": "auth_ok"}, *messages]
        )
        self.sent = []
        self.closed = False

    def settimeout(self, _timeout) -> None:
        pass

    def send(self, text) -> None:
        self.sent.append(json.loads(text))

    def recv(self) -> str:
        return json.dumps(self.messages.popleft())

    def close(self) -> None:
        self.closed = True


class HomeAssistantPhonePowerTests(unittest.IsolatedAsyncioTestCase):
    """Verify template values and real entity service / trigger correlation."""

    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="phone-native-ha-")
        self.hass = HomeAssistant(self.temp.name)
        loader.async_setup(self.hass)
        self.hass.config_entries = config_entries.ConfigEntries(self.hass, {})
        await loader.async_get_custom_components(self.hass)
        self.assertTrue(await bootstrap.async_load_base_functionality(self.hass))
        self.projector = Projector(self.hass)
        self.projector.async_write_ha_state()
        self.hass.states.async_set("binary_sensor.projector_hdmi_connected", "off")
        self.hass.states.async_set("sensor.kodi_service_state", "off")
        self.connection = Connection()

        async def wake(call) -> Any:
            return await service.entity_service_call(
                self.hass,
                {power.PROJECTOR: self.projector},
                "async_wake_if_current",
                call,
            )

        self.hass.services.async_register("ekf_appliances", "wake_if_current", wake)

    async def asyncTearDown(self) -> None:
        for unsubscribe in self.connection.subscriptions.values():
            unsubscribe()
        await self.hass.async_stop()
        self.temp.cleanup()

    def snapshot(self) -> dict[str, Any]:
        value = Template(power.SNAPSHOT_TEMPLATE, self.hass).async_render(
            parse_result=False
        )
        return json.loads(value)

    def dispatch(self, handler, message) -> None:
        # ActiveConnection normally normalizes the wire payload before dispatch.
        schema = handler._ws_schema
        handler(self.hass, self.connection, schema(message) if schema else message)

    async def wake_messages(self) -> list[dict[str, Any]]:
        self.dispatch(
            commands.handle_subscribe_trigger,
            {
                "id": 1,
                "type": "subscribe_trigger",
                "trigger": {"platform": "state", "entity_id": power.PROJECTOR},
            },
        )
        await self.connection.wait_for(1)
        self.dispatch(
            commands.handle_call_service,
            {
                "id": 2,
                "type": "call_service",
                "domain": "ekf_appliances",
                "service": "wake_if_current",
                "service_data": {"expected_revision": "before"},
                "target": {"entity_id": power.PROJECTOR},
                "return_response": False,
            },
        )
        await self.connection.wait_for(2)
        await self.hass.async_block_till_done()
        self.assertTrue(
            all(row.get("success", True) for row in self.connection.messages),
            (self.connection.messages, self.connection.exceptions),
        )
        return self.connection.messages

    async def test_real_snapshot_template_preserves_off_without_actions(self) -> None:
        before = self.hass.states.get(power.PROJECTOR)
        observed = power.parse_snapshot(self.snapshot())
        self.assertEqual(observed.revision, "before")
        self.assertFalse(observed.ready)
        self.assertIs(self.hass.states.get(power.PROJECTOR), before)

    async def _assert_wake_order(self, *, result_first: bool) -> None:
        messages = await self.wake_messages()
        acknowledgement = next(
            row for row in messages if row.get("id") == 1 and row["type"] == "result"
        )
        event = next(row for row in messages if row["type"] == "event")
        result = next(row for row in messages if row.get("id") == 2)
        state = event["event"]["variables"]["trigger"]["to_state"]
        self.assertEqual(state["context"]["id"], result["result"]["context"]["id"])
        self.assertEqual(state["attributes"]["power_intent_revision"], "accepted")
        ordered = [result, event] if result_first else [event, result]
        socket = RecordedSocket([acknowledgement, *ordered])
        snapshot = self.snapshot()
        gate = power.PowerGate(
            "synthetic-token",
            http=lambda _deadline: snapshot,
            connect=lambda _timeout: socket,
        )
        ready = gate.wake_if_current("before", time.monotonic() + 5)
        self.assertTrue(ready.ready)
        self.assertEqual(ready.revision, "accepted")
        self.assertTrue(socket.closed)
        self.assertEqual(socket.sent[-1]["service"], "wake_if_current")

    async def test_real_result_before_trigger_is_correlated(self) -> None:
        await self._assert_wake_order(result_first=True)

    async def test_real_trigger_before_result_is_correlated(self) -> None:
        await self._assert_wake_order(result_first=False)
