"""Keep POWER routed to an accepted projector wake while Kodi is pending."""

# Preserve nonpackage discovery and concrete unittest assertion contexts.
# ruff: noqa: INP001, PT009, PT027
from __future__ import annotations

import asyncio
import runpy
import types
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import yaml
from homeassistant.core import Context, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import DATA_DOMAIN_PLATFORM_ENTITIES
from homeassistant.helpers.script import Script, script_stack_cv

from custom_components import ekf_appliances as integration
from custom_components.ekf_appliances import power_pair as power_module
from custom_components.ekf_appliances.media_player import ProjectorMediaPlayer
from custom_components.ekf_appliances.power_pair import PowerEndpoint, PowerPair
from custom_components.ekf_appliances.samsung_tv import SamsungTvMediaPlayer

ROOT = Path(__file__).resolve().parents[2]
remote = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_universal_remote_dispatch.py")))
)


class PackageLoader(yaml.SafeLoader):
    """Keep source-only secret references inert."""


PackageLoader.add_constructor(
    "!secret", lambda loader, node: loader.construct_scalar(node)
)


class AcceptedWakeFocusTests(unittest.IsolatedAsyncioTestCase):
    """Use actual HA scripts, dispatcher, projector method and PowerPair."""

    async def asyncSetUp(self) -> None:
        self.remote = remote.UniversalRemoteDispatchTests("runTest")
        await self.remote.asyncSetUp()
        self.hass = self.remote.hass
        self.values = {"display": False, "player": False}
        self.commands = []
        self.played = []
        self.tasks = []
        self.media_scripts = {}
        self.kodi_entered = asyncio.Event()
        self.kodi_release = asyncio.Event()
        self.wake_waiting = asyncio.Event()
        self.toggle_entered = asyncio.Event()
        self.off_accepted = asyncio.Event()
        self.route_entered = asyncio.Event()
        self.route_release = asyncio.Event()
        self.hold_route = False
        self.toggle_target = None
        self.runtime = types.SimpleNamespace(
            available=True,
            remote_entity_id="remote.synthetic",
            entry=types.SimpleNamespace(data={}),
            projector_power_state=False,
            projector_power_pair=None,
        )
        self.projector = object.__new__(ProjectorMediaPlayer)
        self.projector.runtime = self.runtime
        self.projector.hass = self.hass
        self.pair = PowerPair(
            "Private projector",
            PowerEndpoint(lambda: self.values["display"], self.display_command),
            PowerEndpoint(lambda: self.values["player"], self.player_command),
            changed=self.publish,
        )
        self.runtime.projector_power_pair = self.pair
        self.pair.start()
        self.publish()
        self.hass.states.async_set(remote.TV, "on")
        self.hass.states.async_set("script.remote_mode_select_pair", "off")
        self.hass.services.async_register(
            "ekf_appliances",
            "wake_if_current",
            self.wake,
            supports_response=SupportsResponse.OPTIONAL,
        )
        self.hass.services.async_register("media_player", "toggle", self.toggle)
        self.hass.services.async_register(
            "script",
            "remote_mode_select_pair",
            self.route,
            supports_response=SupportsResponse.OPTIONAL,
        )
        for name in ("host_kodi_media_select", "host_kodi_media_play"):
            self.hass.services.async_register(
                "rest_command",
                name,
                self.media_response,
                supports_response=SupportsResponse.OPTIONAL,
            )
        self.install_media_scripts()
        original = asyncio.shield

        def observe_wait(future) -> asyncio.Future:
            if future is self.pair._future and self.pair.target is True:
                self.wake_waiting.set()
            return original(future)

        self.shield_observation = patch.object(
            power_module.asyncio, "shield", observe_wait
        )
        self.shield_observation.start()

    def publish(self) -> None:
        """Expose only this isolated pair's actual accepted intent and feedback."""
        self.runtime.projector_power_state = self.values["display"]
        self.hass.states.async_set(
            "binary_sensor.projector_hdmi_connected",
            "on" if self.values["display"] else "off",
        )
        self.hass.states.async_set(
            "media_player.projector",
            "on" if self.values["display"] else "off",
            self.projector.extra_state_attributes,
        )
        if self.pair.last_intent is False:
            self.off_accepted.set()

    async def display_command(self, target) -> None:
        self.commands.append(("display", target))
        self.values["display"] = target
        self.pair.observe()
        self.publish()

    async def player_command(self, target) -> None:
        self.commands.append(("player", target))
        if target:
            self.kodi_entered.set()
            await self.kodi_release.wait()
        self.values["player"] = target
        self.pair.observe()
        self.publish()

    async def wake(self, call) -> dict:
        """Use the real native projector implementation behind the HA boundary."""
        data = dict(call.data)
        self.assertEqual(data.pop("entity_id"), ["media_player.projector"])
        return {
            "media_player.projector": await self.projector.async_wake_if_current(**data)
        }

    async def toggle(self, call) -> None:
        self.toggle_target = call.data["entity_id"]
        if isinstance(self.toggle_target, list):
            (self.toggle_target,) = self.toggle_target
        self.toggle_entered.set()
        if self.toggle_target == "media_player.projector":
            await self.projector.async_toggle()
        else:
            self.assertEqual(self.toggle_target, remote.TV)
            self.hass.states.async_set(remote.TV, "off")

    async def route(self, call) -> dict | None:
        if stack := script_stack_cv.get():
            script_stack_cv.set(stack.copy())
        result = await self.remote.scripts["remote_mode_select_pair"].async_run(
            dict(call.data), context=call.context
        )
        self.route_entered.set()
        if self.hold_route:
            await self.route_release.wait()
        return result.service_response if result else None

    def install_media_scripts(self) -> None:
        package = yaml.load(
            (ROOT / "packages/kodi_media.yaml").read_text(),
            Loader=PackageLoader,  # noqa: S506 - This loader derives from SafeLoader.
        )
        for name, config in package["script"].items():
            script = Script(
                self.hass,
                cv.SCRIPT_SCHEMA(config["sequence"]),
                name,
                "script",
                script_mode=config.get("mode", "single"),
            )
            self.media_scripts[name] = script

            async def run(call, script=script) -> object:
                if stack := script_stack_cv.get():
                    script_stack_cv.set(stack.copy())
                result = await script.async_run(dict(call.data), context=call.context)
                return result.service_response if result else None

            self.hass.services.async_register(
                "script", name, run, supports_response=SupportsResponse.OPTIONAL
            )

    async def media_response(self, call) -> dict:
        selected = {
            "content_key": "movie:synthetic:2026",
            "torrent_hash": "a" * 40,
            "asset_id": "a" * 40 + ":0",
        }
        if call.service.endswith("_play"):
            self.played.append(dict(call.data))
            return {
                "status": 200,
                "content": {"ok": True, "kodi": "playing", "selection": selected},
            }
        return {
            "status": 200,
            "content": {"ok": True, "ready": True, "selection": selected},
        }

    def start_media(self) -> asyncio.Task:
        task = asyncio.create_task(
            self.media_scripts["kodi_movie_on_projector"].async_run(
                {}, context=Context()
            )
        )
        self.tasks.append(task)
        return task

    async def asyncTearDown(self) -> None:
        self.kodi_release.set()
        self.route_release.set()
        for script in self.media_scripts.values():
            await script.async_stop()
        await self.pair.close()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.shield_observation.stop()
        await self.remote.asyncTearDown()

    async def test_power_dispatch_cancels_accepted_projector_startup(self) -> None:
        """Actual remote POWER addresses the pending projector, leaving TV on."""
        playback = self.start_media()
        await asyncio.wait_for(self.wake_waiting.wait(), 2)
        await asyncio.wait_for(self.kodi_entered.wait(), 2)
        power = asyncio.create_task(
            self.remote.run_automation("universal_remote_dispatcher", "power")
        )
        self.tasks.append(power)
        await asyncio.wait_for(self.toggle_entered.wait(), 2)
        self.assertEqual(self.toggle_target, "media_player.projector")
        await asyncio.wait_for(self.off_accepted.wait(), 2)
        self.kodi_release.set()
        await asyncio.wait_for(
            asyncio.gather(playback, power, return_exceptions=True), 2
        )
        self.assertFalse(self.pair.last_intent)
        self.assertEqual(self.hass.states.get(remote.TV).state, "on")
        self.assertEqual(self.played, [])

    async def test_rejected_wake_never_changes_focus_or_power(self) -> None:
        """Revision, missing pair, unknown display and IR guards precede routing."""
        for reason in ("stale", "no_pair", "unknown", "ir_unavailable"):
            with self.subTest(reason=reason):
                self.runtime.projector_power_pair = (
                    None if reason == "no_pair" else self.pair
                )
                self.values["display"] = None if reason == "unknown" else False
                self.runtime.available = reason != "ir_unavailable"
                revision = "older:0" if reason == "stale" else self.pair.intent_revision
                with self.assertRaises(HomeAssistantError):
                    await self.projector.async_wake_if_current(
                        revision, route_focus=True
                    )
                self.assertEqual(
                    self.hass.states.get("input_select.universal_remote_pair").state,
                    "tv",
                )
                self.assertFalse(self.route_entered.is_set())
                self.assertEqual(self.commands, [])
                self.assertIsNone(self.pair.last_intent)
        self.runtime.projector_power_pair = self.pair

    async def test_new_off_during_routing_cannot_authorize_playback(self) -> None:
        """A routing await cannot adopt a later owner's power intent."""
        self.hold_route = True
        playback = self.start_media()
        await asyncio.wait_for(self.route_entered.wait(), 2)
        off = asyncio.create_task(self.pair.request(target=False))
        self.tasks.append(off)
        await asyncio.wait_for(self.off_accepted.wait(), 2)
        self.route_release.set()
        self.kodi_release.set()
        await asyncio.wait_for(asyncio.gather(playback, off, return_exceptions=True), 2)
        self.assertFalse(self.pair.last_intent)
        self.assertEqual(self.played, [])
        self.assertEqual(self.hass.states.get(remote.TV).state, "on")

    async def test_completed_current_wake_routes_and_plays_exact_selection(
        self,
    ) -> None:
        """Finishing power before the routing callback returns stays valid."""
        self.kodi_release.set()
        await asyncio.wait_for(self.start_media(), 2)
        self.assertTrue(self.route_entered.is_set())
        self.assertEqual(
            self.hass.states.get("input_select.universal_remote_pair").state,
            "projector",
        )
        self.assertEqual(len(self.played), 1)
        self.assertEqual(self.played[0]["torrent_hash"], "a" * 40)
        self.assertEqual(
            self.played[0]["expected_power_intent_revision"], self.pair.intent_revision
        )

    async def install_native_dispatch(self) -> SamsungTvMediaPlayer:
        """Register the unchanged production schema and native entity dispatcher."""
        self.projector.entity_id = "media_player.projector"
        self.projector._attr_should_poll = False
        television = object.__new__(SamsungTvMediaPlayer)
        television.hass = self.hass
        television.runtime = self.runtime
        television.entity_id = remote.TV
        television._attr_should_poll = False
        self.runtime.tv_power_pair = self.pair
        self.hass.data.setdefault(DATA_DOMAIN_PLATFORM_ENTITIES, {})[
            ("media_player", "ekf_appliances")
        ] = {
            self.projector.entity_id: self.projector,
            television.entity_id: television,
        }
        with (
            patch.object(integration, "async_register_commands"),
            patch.object(integration, "resolved_host_config", return_value={}),
        ):
            await integration.async_setup(self.hass, {})
        return television

    async def native_wake(self, entity_id, options, *, context=None) -> dict:
        """Cross actual HA schema, target, permissions and entity-call handling."""
        return await self.hass.services.async_call(
            "ekf_appliances",
            "wake_if_current",
            {
                "entity_id": entity_id,
                "expected_revision": self.pair.intent_revision,
                **options,
            },
            blocking=True,
            return_response=True,
            context=context,
        )

    async def test_native_samsung_dispatch_handles_optional_projector_flag(
        self,
    ) -> None:
        """False and absent keep TV behavior; true refuses before any intent."""
        television = await self.install_native_dispatch()
        original = self.pair.intent_revision
        (refused,) = await asyncio.gather(
            self.native_wake(television.entity_id, {"route_focus": True}),
            return_exceptions=True,
        )
        with self.subTest(route_focus=True):
            self.assertIsInstance(refused, HomeAssistantError)
            self.assertIn("projector", str(refused).lower())
        self.assertEqual(self.pair.intent_revision, original)
        self.assertIsNone(self.pair.last_intent)
        self.assertEqual(self.commands, [])
        self.assertFalse(self.route_entered.is_set())
        self.values.update(display=True, player=True)
        for options in ({"route_focus": False}, {}):
            with self.subTest(options=options):
                (response,) = await asyncio.gather(
                    self.native_wake(television.entity_id, options),
                    return_exceptions=True,
                )
                self.assertIsInstance(response, dict)
                self.assertEqual(
                    response[television.entity_id]["accepted_revision"],
                    self.pair.intent_revision,
                )
                self.assertFalse(self.route_entered.is_set())
                self.assertEqual(self.commands, [])

    async def test_slow_current_wake_keeps_focus_after_native_target_clears(
        self,
    ) -> None:
        """A virtual 75-second startup cannot expire the accepted wake's focus."""
        clock = [datetime(2026, 11, 15, 13, tzinfo=UTC)]
        with (
            patch.object(remote.dt_util, "now", side_effect=lambda: clock[0]),
            patch.object(remote.dt_util, "utcnow", side_effect=lambda: clock[0]),
        ):
            playback = self.start_media()
            await asyncio.wait_for(self.wake_waiting.wait(), 2)
            await asyncio.wait_for(self.kodi_entered.wait(), 2)
            self.assertIs(self.pair.target, expr2=True)
            clock[0] += timedelta(seconds=75)
            self.kodi_release.set()
            await asyncio.wait_for(playback, 2)
            self.assertIsNone(self.pair.target)
            self.assertEqual(len(self.played), 1)
            route = await self.remote.prepare_mode("power_state")
            self.assertEqual(route["pair"], "projector")
            self.assertEqual(
                self.hass.states.get("input_text.universal_remote_focus_seconds").state,
                "300",
            )
            self.remote.calls.clear()
            await self.remote.run_automation("universal_remote_dispatcher", "up")
            self.assertEqual(
                self.remote.appliance_calls(),
                [
                    (
                        "kodi.call_method",
                        {"entity_id": "media_player.home", "method": "Input.Up"},
                    )
                ],
            )
            self.assertEqual(self.hass.states.get(remote.TV).state, "on")

    async def test_dispatch_captures_context_before_acceptance_publishes(
        self,
    ) -> None:
        """Publishing another entity context cannot replace the caller's context."""
        await self.install_native_dispatch()
        original = Context(user_id="allowed-caller")
        replacement = Context(user_id="later-owner")
        calls = []
        user = types.SimpleNamespace(is_admin=True)
        auth = types.SimpleNamespace(async_get_user=AsyncMock(return_value=user))

        def changed() -> None:
            self.publish()
            if self.pair.target is True:
                self.projector.async_set_context(replacement)

        async def route(call) -> dict | None:
            calls.append(call.context)
            return await self.route(call)

        self.pair.changed = changed
        self.hass.services.async_register("script", "remote_mode_select_pair", route)
        self.kodi_release.set()
        with patch.object(self.hass, "auth", auth, create=True):
            response = await self.native_wake(
                self.projector.entity_id, {"route_focus": True}, context=original
            )
        self.assertEqual(
            response[self.projector.entity_id]["accepted_revision"],
            self.pair.intent_revision,
        )
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0], original)
        self.assertIs(self.projector._context, replacement)

    async def test_nested_route_retains_restricted_caller_context(self) -> None:
        """An offline script permission stub cannot receive a system context."""
        await self.install_native_dispatch()
        context = Context(user_id="restricted-caller")
        calls = []
        checked = []

        def may_control(entity_id, permission) -> bool:
            checked.append((entity_id, permission))
            return entity_id == self.projector.entity_id

        async def protected_route(call) -> None:
            calls.append(call.context)
            if call.context.user_id == context.user_id:
                raise Unauthorized(context=call.context)
            await self.route(call)

        user = types.SimpleNamespace(
            is_admin=False,
            permissions=types.SimpleNamespace(check_entity=may_control),
        )
        auth = types.SimpleNamespace(async_get_user=AsyncMock(return_value=user))
        self.hass.services.async_register(
            "script", "remote_mode_select_pair", protected_route
        )
        self.kodi_release.set()
        with (
            patch.object(self.hass, "auth", auth, create=True),
            self.assertRaises(Unauthorized),
        ):
            await self.native_wake(
                self.projector.entity_id, {"route_focus": True}, context=context
            )
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0], context)
        self.assertEqual(checked, [(self.projector.entity_id, "control")])
        self.assertFalse(self.route_entered.is_set())
        self.assertEqual(
            self.hass.states.get("input_select.universal_remote_pair").state, "tv"
        )
        self.assertEqual(self.played, [])


if __name__ == "__main__":
    unittest.main()
