"""Native HA service and button registration contracts without device actions."""

# Preserve the repository's nonpackage stdlib unittest discovery and assertions.
# ruff: noqa: PT009, PT027, INP001
import asyncio
import copy
import importlib
import importlib.util
import inspect
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
HA_AVAILABLE = importlib.util.find_spec("homeassistant") is not None

if HA_AVAILABLE:
    # Match HA startup: its bootstrap installs the active schema implementation.
    importlib.import_module("homeassistant")
    vol = importlib.import_module("voluptuous")
    from homeassistant.components.button import ButtonEntity
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.const import Platform
    from homeassistant.core import Context, SupportsResponse, valid_entity_id
    from homeassistant.exceptions import Unauthorized


class Registry:
    """Capture the actual native admin wrapper and validate its service schema."""

    def __init__(self) -> None:
        self.records = {}
        self.device_calls = 0

    def async_register(
        self, domain, name, handler, schema, supports_response, **_kwargs: Any
    ) -> None:
        self.records[name] = (domain, handler, schema, supports_response)

    async def invoke(self, name, user_id, payload) -> Any:

        _domain, handler, schema, _supports = self.records[name]
        call = SimpleNamespace(context=Context(user_id=user_id), data=schema(payload))
        return await handler(call)

    async def async_call(self, *_args: Any, **_kwargs: Any) -> None:
        self.device_calls += 1
        message = "Registration must not execute a device or script action"
        raise AssertionError(message)


class NativeHass:
    """Supply in-memory entries to native HA's real administrative wrapper."""

    def __init__(self) -> None:
        self.services = Registry()
        self.data = {}
        self.states_by_id = {}
        self.states = SimpleNamespace(get=self.states_by_id.get)
        self.entries = {
            "smart": SimpleNamespace(
                entry_id="smart",
                state=ConfigEntryState.LOADED,
                domain="yandex_smart_home",
                disabled_by=None,
                data={"connection_type": "cloud", "cloud_instance": {"id": "instance"}},
                options={
                    "user_id": "owner",
                    "entry_aliases": False,
                    "filter": {"include_entities": ["light.owner"]},
                },
            ),
            "station": SimpleNamespace(
                entry_id="station",
                domain="yandex_station",
                disabled_by=None,
                data={"cookie": "SYNTHETIC_COOKIE"},
                options={},
            ),
        }
        self.writes = []
        self.config_entries = SimpleNamespace(
            async_get_entry=self.entries.get,
            async_entries=lambda domain: [
                row for row in self.entries.values() if row.domain == domain
            ],
            async_update_entry=self.update,
        )
        self.auth = SimpleNamespace(async_get_user=self.user)

    async def user(self, user_id) -> Any:
        return SimpleNamespace(is_admin=user_id == "administrator")

    def update(self, entry, *, options) -> None:
        entry.options = copy.deepcopy(options)
        self.writes.append(copy.deepcopy(options))

    def async_run_hass_job(self, job, *args: Any) -> Any:
        # HA's admin wrapper awaits a task; callback jobs return no response.
        if inspect.iscoroutinefunction(job.target):
            return asyncio.create_task(job.target(*args))
        job.target(*args)
        return None


@unittest.skipUnless(
    HA_AVAILABLE, "Run this bounded file in the existing HA environment"
)
class NativeMediaControlTests(unittest.IsolatedAsyncioTestCase):
    """Use real admin registration, voluptuous schemas, and ButtonEntity metadata."""

    async def asyncSetUp(self) -> None:
        self.module_patch = patch.dict(sys.modules)
        self.module_patch.start()
        self.addCleanup(self.module_patch.stop)
        package = ROOT / "custom_components/kodi_media_control"
        spec = importlib.util.spec_from_file_location(
            "_kodi_control_native_test",
            package / "__init__.py",
            submodule_search_locations=[str(package)],
        )
        self.module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.module
        spec.loader.exec_module(self.module)
        self.button = importlib.import_module(spec.name + ".button")
        self.hass = NativeHass()
        self.aliases = []
        self.config = {
            "kodi_media_control": {},
            "yandex_station": {"domain": "yandex.com", "proxy": None, "ssl": False},
        }
        with patch.object(
            self.module.discovery, "async_load_platform", self.load_platform
        ):
            self.assertTrue(await self.module.async_setup(self.hass, self.config))
        self.ids = {"smart_home_entry_id": "smart", "station_entry_id": "station"}

    async def load_platform(self, hass, platform, integration, info, config) -> None:

        self.assertIs(hass, self.hass)
        self.assertEqual(platform, Platform.BUTTON)
        self.assertEqual(integration, "kodi_media_control")
        self.assertIs(config, self.config)
        await self.button.async_setup_platform(hass, {}, self.add_entities, info)

    def add_entities(self, entities) -> None:

        self.assertEqual(len(entities), 2)
        for entity in entities:
            self.assertIsInstance(entity, ButtonEntity)
            self.assertTrue(valid_entity_id(entity.entity_id))
            entity.hass = self.hass
            attributes = entity.extra_state_attributes
            self.hass.states_by_id[entity.entity_id] = SimpleNamespace(
                state="unknown",
                attributes=attributes,
            )
            self.aliases.append(entity)

    async def test_setup_registers_alias_metadata_without_executing_actions(
        self,
    ) -> None:
        self.assertEqual(len(self.aliases), 2)
        self.assertEqual(
            {row.extra_state_attributes["kodi_media_script"] for row in self.aliases},
            {"script.kodi_movie_on_projector", "script.kodi_series_on_projector"},
        )
        result = await self.hass.services.invoke("context", "administrator", self.ids)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["exports"]), 2)
        self.assertEqual(self.hass.services.device_calls, 0)
        self.assertEqual(self.hass.writes, [])

    async def test_native_admin_wrapper_and_response_contract_are_enforced(
        self,
    ) -> None:

        for name in ("context", "expose"):
            self.assertEqual(self.hass.services.records[name][3], SupportsResponse.ONLY)
            payload = dict(self.ids)
            if name == "expose":
                payload["expected_revision"] = "0" * 64
            for user_id in ("regular-user", None):
                with (
                    self.subTest(service=name, user=user_id),
                    self.assertRaises(Unauthorized),
                ):
                    await self.hass.services.invoke(name, user_id, payload)
        self.assertEqual(self.hass.writes, [])

    async def test_native_service_rejects_stale_options_and_returns_fresh_result(
        self,
    ) -> None:
        before = await self.hass.services.invoke("context", "administrator", self.ids)
        options = self.hass.entries["smart"].options
        options["user_id"] = "new-owner"
        options["filter"]["include_entities"].append("switch.owner-added")
        stale = await self.hass.services.invoke(
            "expose",
            "administrator",
            {**self.ids, "expected_revision": before["revision"]},
        )
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["error"], "exposure_revision_conflict")
        self.assertEqual(self.hass.writes, [])
        current = await self.hass.services.invoke("context", "administrator", self.ids)
        result = await self.hass.services.invoke(
            "expose",
            "administrator",
            {**self.ids, "expected_revision": current["revision"]},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.hass.entries["smart"].options["user_id"], "new-owner")
        self.assertIn(
            "switch.owner-added",
            self.hass.entries["smart"].options["filter"]["include_entities"],
        )
        self.assertEqual(self.hass.services.device_calls, 0)

    async def test_native_schema_rejects_arbitrary_exposure_payload(self) -> None:

        with self.assertRaises(vol.Invalid):
            await self.hass.services.invoke(
                "expose",
                "administrator",
                {
                    **self.ids,
                    "expected_revision": "0" * 64,
                    "entities": ["switch.foreign"],
                },
            )
        self.assertEqual(self.hass.writes, [])

    async def test_exposure_checks_active_entry_and_current_native_filter(self) -> None:
        schema = importlib.import_module(
            "homeassistant.helpers.entityfilter"
        ).FILTER_SCHEMA
        entry = self.hass.entries["smart"]
        control = self.hass.data["kodi_media_control"]
        alias = control.binding("smart")["exports"][0]["entity_id"]
        cases = (
            (
                "config_entry",
                {"include_domains": ["button"]},
                {"include_domains": ["button"]},
                False,
                True,
            ),
            (
                "config_entry",
                {"include_domains": ["light"]},
                {"include_domains": ["button"]},
                False,
                False,
            ),
            (
                "config_entry",
                {"include_domains": ["button"]},
                {"include_domains": ["light"]},
                False,
                False,
            ),
            (
                "config_entry",
                {"include_domains": ["button"]},
                {"include_domains": ["button"]},
                True,
                False,
            ),
            (
                "config_entry",
                {"include_domains": ["button"], "exclude_entities": [alias]},
                {"include_domains": ["button"]},
                False,
                False,
            ),
            ("config_entry", {}, {"include_domains": ["button"]}, False, False),
            (
                "yaml",
                {"include_domains": ["button"]},
                {"include_domains": ["button"]},
                False,
                True,
            ),
            (
                "yaml",
                {"include_domains": ["light"]},
                {"include_domains": ["button"]},
                False,
                False,
            ),
        )
        for source, current, loaded, previous_entry, expected in cases:
            with self.subTest(
                source=source,
                current=current,
                loaded=loaded,
                previous_entry=previous_entry,
            ):
                entry.options.update(
                    filter_source=source, filter=copy.deepcopy(current)
                )
                active_filter = schema(loaded)
                native = SimpleNamespace(
                    entry=copy.copy(entry) if previous_entry else entry,
                    should_expose=active_filter,
                )
                self.hass.data["yandex_smart_home"] = SimpleNamespace(
                    get_entry_data=lambda _entry, native=native: native,
                    get_entity_filter_from_yaml=lambda current=current: schema(current),
                )
                self.assertEqual(
                    self.module.native_alias_exposed(self.hass, entry, alias), expected
                )
                self.assertEqual(
                    control.context("smart", "station")["aliases_exposed"], expected
                )
        del self.hass.data["yandex_smart_home"]
        self.assertFalse(self.module.native_alias_exposed(self.hass, entry, alias))
        self.assertEqual(self.hass.services.device_calls, 0)

    async def test_exposure_requires_loaded_entry_with_retained_native_cache(
        self,
    ) -> None:
        """Cached entry/filter state cannot authorize an unloaded integration."""
        entry = self.hass.entries["smart"]
        entry.options.update(
            filter_source="config_entry", filter={"include_domains": ["button"]}
        )
        control = self.hass.data["kodi_media_control"]
        alias = control.binding("smart")["exports"][0]["entity_id"]
        schema = importlib.import_module(
            "homeassistant.helpers.entityfilter"
        ).FILTER_SCHEMA
        native = SimpleNamespace(
            entry=entry, should_expose=schema(entry.options["filter"])
        )
        lookup = Mock(return_value=native)
        self.hass.data["yandex_smart_home"] = SimpleNamespace(get_entry_data=lookup)
        cases = (
            (ConfigEntryState.NOT_LOADED, False),
            (ConfigEntryState.SETUP_RETRY, False),
            (ConfigEntryState.LOADED, True),
        )
        for state, expected in cases:
            with self.subTest(state=state):
                entry.state = state
                lookup.reset_mock()
                self.assertEqual(
                    self.module.native_alias_exposed(self.hass, entry, alias), expected
                )
                result = await self.hass.services.invoke(
                    "context", "administrator", self.ids
                )
                self.assertEqual(result["aliases_exposed"], expected)
                self.assertIs(native.entry, entry)
                if expected:
                    lookup.assert_called()
                else:
                    lookup.assert_not_called()
        self.assertEqual(self.hass.writes, [])
        self.assertEqual(self.hass.services.device_calls, 0)


if __name__ == "__main__":
    unittest.main()
