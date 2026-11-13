"""Voice app actions must await canonical paired power before native launch."""
import asyncio
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import yaml
from homeassistant import loader
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, frame
from homeassistant.helpers.script import Script, script_stack_cv

ROOT = Path(__file__).resolve().parents[2]
TV = "media_player.ue48j5500_ue48j5500"
REMOTE = "remote.televizor"
APPS = {"living_room_netflix": "netflix://",
        "living_room_youtube": "https://www.youtube.com"}


class LivingRoomVoiceAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        package = ROOT / "packages/living_room_apps.yaml"
        self.assertTrue(package.exists(), "Living-room voice app actions are missing")
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        loader.async_setup(self.hass)
        frame.async_setup(self.hass)
        self.calls, self.scripts = [], {}
        self.power_entered, self.power_release = asyncio.Event(), asyncio.Event()
        self.power_release.set()
        self.power_failure = False

        async def boundary(call):
            action = f"{call.domain}.{call.service}"
            self.calls.append((action, deepcopy(dict(call.data))))
            if action == "media_player.turn_on":
                self.power_entered.set()
                await self.power_release.wait()
                if self.power_failure:
                    raise HomeAssistantError("The physical pair did not confirm power")
                self.hass.states.async_set(TV, "idle")

        for domain, service in (("script", "remote_mode_select_pair"),
                                ("media_player", "turn_on"), ("remote", "turn_on")):
            self.hass.services.async_register(domain, service, boundary)
        universal = yaml.safe_load((ROOT / "packages/universal_remote.yaml").read_text())
        self.package = yaml.safe_load(package.read_text())
        configs = {name: universal["script"][name] for name in
                   ("source_to_chromecast", "app_launch_on_chromecast")}
        configs.update(self.package["script"])
        for name, config in configs.items():
            script = Script(self.hass, cv.SCRIPT_SCHEMA(config["sequence"]), name,
                            "script", script_mode=config.get("mode", "single"))
            self.scripts[name] = script

            async def run(call, script=script):
                if stack := script_stack_cv.get():
                    script_stack_cv.set(stack.copy())
                return await script.async_run(dict(call.data), context=call.context)

            self.hass.services.async_register("script", name, run)

    async def asyncTearDown(self):
        if not hasattr(self, "hass"):
            return
        self.power_release.set()
        for script in self.scripts.values():
            await script.async_stop()
        await self.hass.async_stop()
        self.temp.cleanup()

    async def launch(self, name):
        await self.hass.services.async_call("script", name, {}, blocking=True,
                                           context=Context())

    async def test_both_voice_apps_wait_for_tv_and_chromecast_pair_before_native_launch(self):
        for name, package in APPS.items():
            with self.subTest(app=name):
                self.calls.clear()
                self.hass.states.async_set(TV, "off")
                self.hass.states.async_set("media_player.projector", "playing")
                self.hass.states.async_set("input_select.universal_remote_pair", "projector")
                self.power_entered.clear()
                self.power_release.clear()
                operation = asyncio.create_task(self.launch(name))
                try:
                    await asyncio.wait_for(self.power_entered.wait(), 0.5)
                    self.assertFalse(operation.done())
                    self.assertFalse(any(action == "remote.turn_on" for action, _ in self.calls))
                finally:
                    self.power_release.set()
                await operation
                self.assertEqual(self.calls, [
                    ("script.remote_mode_select_pair", {"pair": "tv"}),
                    ("media_player.turn_on", {"entity_id": [TV]}),
                    ("remote.turn_on", {"entity_id": [REMOTE], "activity": package}),
                ])

    async def test_power_failure_never_launches_app_or_falls_back_to_television_ir(self):
        self.power_failure = True
        for name in APPS:
            with self.subTest(app=name):
                self.calls.clear()
                with self.assertRaises(HomeAssistantError):
                    await self.launch(name)
                self.assertEqual([action for action, _ in self.calls],
                                 ["script.remote_mode_select_pair", "media_player.turn_on"])

    async def test_switching_apps_on_an_already_running_tv_still_uses_native_app_api(self):
        self.hass.states.async_set(TV, "playing")
        await self.launch("living_room_netflix")
        await self.launch("living_room_youtube")
        launches = [data for action, data in self.calls if action == "remote.turn_on"]
        self.assertEqual(launches, [
            {"entity_id": [REMOTE], "activity": APPS["living_room_netflix"]},
            {"entity_id": [REMOTE], "activity": APPS["living_room_youtube"]},
        ])
        self.assertNotIn("media_player.turn_off", [action for action, _ in self.calls])


    async def test_other_packages_and_deep_links_keep_the_exact_activity(self):
        for activity in (
            "com.disney.disneyplus",
            "https://www.youtube.com/watch?v=example&list=literal",
            "netflix://title/80057281",
            "intent://literal#Intent;scheme=custom;end",
        ):
            with self.subTest(activity=activity):
                self.calls.clear()
                await self.hass.services.async_call(
                    "script", "app_launch_on_chromecast", {"activity": activity},
                    blocking=True, context=Context(),
                )
                launches = [data for action, data in self.calls
                            if action == "remote.turn_on"]
                self.assertEqual(launches, [
                    {"entity_id": [REMOTE], "activity": activity},
                ])
