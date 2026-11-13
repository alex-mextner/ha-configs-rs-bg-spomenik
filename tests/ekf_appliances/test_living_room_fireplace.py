"""Run the actual fireplace YAML through HA Script at its power/playback boundaries."""
import asyncio
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import yaml
from homeassistant import loader
from homeassistant.core import Context, HomeAssistant, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, frame
from homeassistant.helpers.script import Script, script_stack_cv
from homeassistant.helpers.trace import trace_clear, trace_get
from homeassistant.util import dt as dt_util

ROOT = Path(__file__).resolve().parents[2]
PROJECTOR = "media_player.projector"
KODI = "media_player.home"
FILE = "/home/ultra/KodiLibrary/Ambience/fireplace-fastily-1080p.webm"


class LivingRoomFireplaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        package_path = ROOT / "packages/living_room_fireplace.yaml"
        self.assertTrue(package_path.exists(), "Projector fireplace action is missing")
        class Loader(yaml.SafeLoader):
            pass
        Loader.add_constructor("!secret", lambda loader, node: loader.construct_scalar(node))
        self.package = yaml.load(package_path.read_text(), Loader=Loader)
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        loader.async_setup(self.hass)
        frame.async_setup(self.hass)
        self.calls, self.scripts = [], {}
        self.power_failure = False
        self.power_release = asyncio.Event()
        self.power_release.set()
        self.power_entered = asyncio.Event()
        self.power_returned = asyncio.Event()
        self.ready = True
        self.playback = 'fireplace-fastily-1080p.webm'
        self.counter = 0
        self.completed = []
        self.last_trace = []
        self.proof_ok = True
        self.hass.states.async_set(KODI, "unavailable")
        self.hass.states.async_set(PROJECTOR, "off", {
            "power_intent_revision": "epoch:0", "last_power_intent": False,
            "power_sync_target": None, "power_sync_error": None,
        })
        self.hass.states.async_set("binary_sensor.projector_hdmi_connected", "off")
        self.hass.states.async_set("sensor.kodi_service_state", "off")

        async def boundary(call):
            action = f"{call.domain}.{call.service}"
            self.calls.append((action, deepcopy(dict(call.data))))
            if action == "media_player.turn_on":
                self.power_entered.set()
                await self.power_release.wait()
                if self.power_failure:
                    raise HomeAssistantError("Physical pair did not confirm power")
                self.counter += 1
                self.hass.states.async_set(PROJECTOR, "idle", {
                    "power_intent_revision": f"epoch:{self.counter}",
                    "last_power_intent": True, "power_sync_target": None,
                    "power_sync_error": None,
                })
                self.hass.states.async_set("binary_sensor.projector_hdmi_connected", "on")
                self.hass.states.async_set("sensor.kodi_service_state", "on")
                if self.ready:
                    self.hass.states.async_set(KODI, "idle")
                self.power_returned.set()
            elif action == "rest_command.host_kodi_fireplace":
                stamp = dt_util.utcnow().isoformat()
                proof = {"ok": self.proof_ok, "state": "playing" if self.proof_ok else "error",
                         "owned": self.proof_ok, "file_matches": self.proof_ok,
                         "repeat": "one" if self.proof_ok else "off", "observed_at": stamp}
                self.hass.states.async_set("sensor.living_room_fireplace", proof["state"], proof)
                if self.playback is not None:
                    self.hass.states.async_set(KODI, "playing", {"media_title": self.playback})
                return {"status": 200, "content": proof}
            elif action == "test.completed":
                self.completed.append(True)

        for domain, service in (
            ("script", "remote_mode_select_pair"),
            ("media_player", "turn_on"), ("homeassistant", "update_entity"),
            ("test", "completed"),
        ):
            self.hass.services.async_register(domain, service, boundary)
        self.hass.services.async_register(
            "rest_command", "host_kodi_fireplace", boundary,
            supports_response=SupportsResponse.OPTIONAL,
        )

        universal = yaml.safe_load((ROOT / "packages/universal_remote.yaml").read_text())
        configs = {name: universal["script"][name] for name in ("source_to_pc", "source_to_projector")}
        configs.update(self.package["script"])

        def short_timeouts(value):
            """Accelerate only wall-clock expiry; keep the real templates/actions."""
            if isinstance(value, dict):
                value = {k: short_timeouts(v) for k, v in value.items()}
                if "wait_template" in value:
                    value["timeout"] = {"milliseconds": 120}
                return value
            if isinstance(value, list):
                return [short_timeouts(v) for v in value]
            return value

        for name, config in configs.items():
            sequence = short_timeouts(config["sequence"])
            if name == "living_room_fireplace":
                sequence.append({"action": "test.completed"})
            script = Script(
                self.hass, cv.SCRIPT_SCHEMA(sequence),
                name, "script", script_mode=config.get("mode", "single"),
            )
            self.scripts[name] = script

            async def run(call, script=script):
                if stack := script_stack_cv.get():
                    script_stack_cv.set(stack.copy())
                result = await script.async_run(dict(call.data), context=call.context)
                return result.service_response if result else None

            self.hass.services.async_register("script", name, run, supports_response=SupportsResponse.OPTIONAL)

    async def asyncTearDown(self):
        if not hasattr(self, "hass"):
            return
        self.power_release.set()
        for script in self.scripts.values():
            await script.async_stop()
        await self.hass.async_stop()
        self.temp.cleanup()

    async def launch(self):
        trace_clear()
        self.completed.clear()
        try:
            await self.hass.services.async_call(
                "script", "living_room_fireplace", {}, blocking=True, context=Context()
            )
        finally:
            # Contextvars belong to this task; a caller awaiting create_task
            # cannot inspect its child's trace context directly.
            self.last_trace = [item.as_dict() for group in (trace_get(clear=False) or {}).values()
                               for item in group]

    def launches(self):
        return [data for action, data in self.calls if action == "rest_command.host_kodi_fireplace"]

    def assert_aborted(self):
        self.assertEqual(self.completed, [])
        nodes = self.last_trace
        self.assertTrue(any(node.get("result", {}).get("error") is True for node in nodes),
                        "Actual HA error stop was not reached")

    async def test_waits_for_both_pair_and_actual_kodi_readiness_then_loops_local_file(self):
        self.ready = False
        self.power_release.clear()
        operation = asyncio.create_task(self.launch())
        try:
            await asyncio.wait_for(self.power_entered.wait(), 0.5)
            self.assertFalse(self.launches())
            self.power_release.set()
            await asyncio.wait_for(self.power_returned.wait(), 0.5)
            await asyncio.sleep(0.01)
            self.assertFalse(operation.done())
            self.assertFalse(self.launches())
            self.hass.states.async_set(KODI, "idle")
            await operation
        finally:
            if not operation.done():
                operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
        self.assertEqual(self.calls, [
            ("script.remote_mode_select_pair", {"pair": "projector"}),
            ("media_player.turn_on", {"entity_id": [PROJECTOR]}),
            ("rest_command.host_kodi_fireplace", {}),
            ("homeassistant.update_entity", {"entity_id": ["sensor.living_room_fireplace"]}),
            ("test.completed", {}),
        ])
        self.assertEqual(self.completed, [True])

    async def test_pair_failure_never_opens_media(self):
        self.power_failure = True
        with self.assertRaises(HomeAssistantError):
            await self.launch()
        self.assertFalse(self.launches())

    async def test_kodi_not_ready_is_an_explicit_failure_without_player_open(self):
        self.ready = False
        await self.launch()
        self.assert_aborted()
        self.assertFalse(self.launches())

    async def test_later_off_intent_cancels_pending_fireplace_without_playback(self):
        self.ready = False
        operation = asyncio.create_task(self.launch())
        try:
            await asyncio.wait_for(self.power_returned.wait(), 0.5)
            await asyncio.sleep(0.01)
            self.hass.states.async_set(PROJECTOR, "off", {
                "power_intent_revision": "epoch:2", "last_power_intent": False,
                "power_sync_target": None, "power_sync_error": None,
            })
            self.hass.states.async_set(KODI, "idle")
            await operation
            self.assert_aborted()
            self.assertFalse(self.launches())
        finally:
            if not operation.done():
                operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)

    async def test_http_success_without_the_observed_unique_title_is_failure_and_never_retried(self):
        for observed in (None, "/some/other/movie.webm"):
            with self.subTest(observed=observed):
                self.calls.clear()
                self.playback = observed
                await self.launch()
                self.assert_aborted()
                self.assertEqual(len(self.launches()), 1)

    async def test_http_200_without_actual_repeat_confirmation_is_an_error_stop(self):
        self.proof_ok = False
        await self.launch()
        self.assert_aborted()
        self.assertEqual(len(self.launches()), 1)

    async def test_yandex_name_is_projector_specific(self):
        entity = self.package["yandex_smart_home"]["entity_config"]["script.living_room_fireplace"]
        self.assertEqual(entity["name"], "Камин на проекторе")
        self.assertEqual(entity["room"], "Гостиная")
