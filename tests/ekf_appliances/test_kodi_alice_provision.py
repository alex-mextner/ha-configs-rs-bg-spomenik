"""Exact Alice actions, duplicate prevention, and uncertain-write reconciliation."""

# The repository invokes these fixtures with stdlib unittest; keep its real
# assertions and exception contexts without adding a pytest runtime dependency.
# Existing nonpackage discovery preserves neighboring top-level imports.
# ruff: noqa: PT009, PT027, INP001
import copy
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "scripts/host/provision_kodi_alice.py"
MOVIE = "script.kodi_movie_on_projector"
SERIES = "script.kodi_series_on_projector"
PHRASE = "Запусти фильм на проекторе"


def existing_scenario() -> dict[str, Any]:
    return {
        "id": "keep",
        "name": "Existing owner scenario",
        "icon": "home",
        "is_active": True,
        "triggers": [
            {
                "trigger": {
                    "type": "scenario.trigger.voice",
                    "value": "Existing owner phrase",
                }
            }
        ],
        "steps": [
            {
                "type": "scenarios.steps.actions.v2",
                "parameters": {
                    "items": [
                        {
                            "id": "existing-device",
                            "type": "step.action.item.device",
                            "value": {
                                "id": "existing-device",
                                "item_type": "device",
                                "capabilities": [
                                    {
                                        "type": "devices.capabilities.on_off",
                                        "state": {"instance": "on", "value": True},
                                    }
                                ],
                            },
                        }
                    ]
                },
            }
        ],
        "settings": {"quiet": True},
    }


class FakeCloud:
    """Model native scenario writes, failures, and concurrent owner changes."""

    def __init__(self) -> None:
        self.rows = {"keep": existing_scenario()}
        binding = device_binding()
        aliases = {row["script_id"]: row["entity_id"] for row in binding["exports"]}
        skill_id = binding["provider"]["skill_id"]
        self.device_rows = [
            {
                "id": "movie-device",
                "external_id": aliases[MOVIE],
                "skill_id": skill_id,
                "capabilities": [{"type": "devices.capabilities.on_off"}],
            },
            {
                "id": "series-device",
                "external_id": aliases[SERIES],
                "skill_id": skill_id,
                "capabilities": [{"type": "devices.capabilities.on_off"}],
            },
        ]
        self.attempts = 0
        self.lose_response = False
        self.drop_write = False
        self.change_existing = False
        self.appear_during_create = None
        self.on_scenarios = None
        self.scenario_reads = 0

    async def devices(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self.device_rows)

    async def scenarios(self) -> dict[str, dict[str, Any]]:
        self.scenario_reads += 1
        if self.on_scenarios:
            self.on_scenarios()
        return copy.deepcopy(self.rows)

    async def create(self, payload, before_dispatch=None) -> str:
        if before_dispatch is not None:
            await before_dispatch()
        self.attempts += 1
        if self.drop_write:
            message = "uncertain"
            raise TimeoutError(message)
        scenario_id = f"new-{self.attempts}"
        self.rows[scenario_id] = dict(
            copy.deepcopy(payload), id=scenario_id, is_active=True
        )
        if self.change_existing:
            self.rows["keep"]["is_active"] = False
        if self.appear_during_create:
            other = self.appear_during_create
            self.rows[other["id"]] = copy.deepcopy(other)
            self.appear_during_create = None
        if self.lose_response:
            self.lose_response = False
            message = "response lost after acceptance"
            raise TimeoutError(message)
        return scenario_id


class NativeRequestTransport:
    """Model the installed native prelude and exact transport dispatch boundary."""

    def __init__(self, cloud: FakeCloud, journal: Path) -> None:
        self.cloud = cloud
        self.journal = journal
        self.preparation_error = False
        self.csrf_hook = None
        self.throttle_hook = None
        self.pending_at_dispatch = []
        self.reject_status: int | None = None
        self.released_statuses: list[int] = []
        self.checks = unittest.TestCase()

    async def throttle(self) -> None:
        if self.throttle_hook:
            self.throttle_hook()

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        if method == "get":
            self.checks.assertEqual(url, "https://yandex.ru/iot")
            if self.csrf_hook:
                self.csrf_hook()
            if self.preparation_error:
                message = "CSRF preparation timed out"
                raise TimeoutError(message)

            async def text() -> str:
                return "test-csrf"

            return SimpleNamespace(status=200, text=text)
        self.checks.assertEqual(method, "post")
        self.checks.assertEqual(url, "https://iot.quasar.yandex.ru/m/v4/user/scenarios")
        self.checks.assertNotIn("before_dispatch", kwargs)
        self.pending_at_dispatch.append(
            json.loads(self.journal.read_text())["operations"]
        )
        if self.reject_status is not None:
            self.cloud.attempts += 1

            async def rejected_body() -> dict[str, Any]:
                return {"status": "error"}

            def release() -> None:
                self.released_statuses.append(self.reject_status)

            return SimpleNamespace(
                status=self.reject_status, json=rejected_body, release=release
            )
        sid = await self.cloud.create(kwargs["json"])

        async def body() -> dict[str, Any]:
            return {"status": "ok", "scenario_id": sid}

        return SimpleNamespace(status=200, json=body)


class NativeRequestSession:
    """Preserve the installed request→preparation→_request call shape."""

    def __init__(self, transport: NativeRequestTransport) -> None:
        self.transport = transport

    def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        return self.transport.request(method, url, **kwargs)

    async def request(
        self, method: str, url: str, *, retry: int = 2, **kwargs: Any
    ) -> Any:
        self.transport.checks.assertEqual(retry, 0)
        await self.transport.throttle()
        csrf = await self._request("get", "https://yandex.ru/iot")
        kwargs["headers"] = {"x-csrf-token": await csrf.text()}
        return await self._request(method, url, **kwargs)


def control_fixture(options: dict[str, Any]) -> tuple[Any, Any, list[dict[str, Any]]]:
    """Use the production atomic guard as the fake HA service implementation."""
    source = ROOT / "custom_components/kodi_media_control/guard.py"
    spec = importlib.util.spec_from_file_location("kodi_control_fixture", source)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    smart = SimpleNamespace(
        entry_id="entry",
        domain="yandex_smart_home",
        disabled_by=None,
        data={"connection_type": "cloud", "cloud_instance": {"id": "local-instance"}},
        options=copy.deepcopy(options),
    )
    station = SimpleNamespace(
        entry_id="station",
        domain="yandex_station",
        disabled_by=None,
        data={"cookie": "private"},
        options={},
    )
    entries = {"entry": smart, "station": station}
    states = {}
    writes = []

    def update(entry, *, options) -> None:
        writes.append(copy.deepcopy(options))
        entry.options = copy.deepcopy(options)

    control = guard.ExposureControl(
        entries.get,
        update,
        states.get,
        {"domain": "yandex.com", "proxy": None, "ssl": False},
        "entry",
    )
    control.is_exposed = lambda entry, entity: (
        entity in entry.options.get("filter", {}).get("include_entities", [])
    )
    for row in control.binding("entry")["exports"]:
        states[row["entity_id"]] = SimpleNamespace(
            attributes={
                "kodi_media_script": row["script_id"],
                "kodi_media_installation": row["installation"],
            }
        )
    return control, smart, writes


def device_binding() -> dict[str, Any]:
    """Model the actual admin service's installation-bound alias response."""
    control, _entry, _writes = control_fixture(
        {
            "filter": {"include_entities": ["light.owner"]},
        }
    )
    binding = control.context("entry", "station")
    control.expose("entry", "station", binding["revision"])
    return control.context("entry", "station")


def fake_exposure(module, options) -> Any:
    class FakeExposure(module.HAExposure):
        """Enforce real service routes and execute the production atomic guard."""

        def __init__(self) -> None:
            super().__init__(
                None,
                "private-token",
                "entry",
                "station",
                lambda *_args, **_kwargs: None,
            )
            self.checks = unittest.TestCase()
            self.control, self.entry, self.write_rows = control_fixture(options)
            self.requests = 0
            self.concurrent_options = None

        @property
        def current(self) -> dict[str, Any]:
            return self.entry.options

        @property
        def writes(self) -> int:
            return len(self.write_rows)

        async def request(self, method, path, payload=None) -> dict[str, Any]:
            self.requests += 1
            self.checks.assertEqual(method, "POST")
            base = "/api/services/kodi_media_control/"
            common = {"smart_home_entry_id": "entry", "station_entry_id": "station"}
            if path == base + "context?return_response":
                self.checks.assertEqual(payload, common)
                return self.control.context("entry", "station")
            self.checks.assertEqual(path, base + "expose?return_response")
            self.checks.assertEqual(set(payload), {*common, "expected_revision"})
            for key, value in common.items():
                self.checks.assertEqual(payload[key], value)
            if self.concurrent_options:
                self.entry.options.update(copy.deepcopy(self.concurrent_options))
            try:
                return self.control.expose(
                    "entry", "station", payload["expected_revision"]
                )
            except RuntimeError as error:
                raise module.ProvisionError(str(error)) from None

    return FakeExposure()


class AliceProvisionTests(unittest.IsolatedAsyncioTestCase):
    """Verify preservation and idempotency against strict native API doubles."""

    def setUp(self) -> None:
        self.assertTrue(
            MODULE.is_file(), "The idempotent Alice helper is not implemented"
        )
        spec = importlib.util.spec_from_file_location("kodi_alice_test", MODULE)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.temp = tempfile.TemporaryDirectory(prefix="ha-kodi-alice-test-")
        self.addCleanup(self.temp.cleanup)
        self.journal = Path(self.temp.name) / "receipt.json"
        self.api = FakeCloud()
        self.current_binding = device_binding()

    def runner(self) -> Any:
        runner = self.module.Provisioner(
            self.api, self.journal, "test-account", lambda *_args, **_kwargs: None
        )
        runner.binding = copy.deepcopy(self.current_binding)

        async def current_context() -> dict[str, Any]:
            return copy.deepcopy(self.current_binding)

        runner.context_check = current_context
        return runner

    def native_runner(self) -> tuple[Any, NativeRequestTransport]:
        runner = self.runner()
        transport = NativeRequestTransport(self.api, self.journal)
        guard = getattr(
            self.module, "guard_native_session_class", lambda native: native
        )
        native = guard(NativeRequestSession)(transport)
        api = self.module.NativeYandexAPI(native, lambda *_args, **_kwargs: None)
        api.devices = self.api.devices
        api.scenarios = self.api.scenarios
        runner.api = api
        return runner, transport

    async def test_progress_logging_failure_before_dispatch_can_be_retried(
        self,
    ) -> None:
        runner, transport = self.native_runner()

        def unavailable_log(stage: str, **_details: Any) -> None:
            if stage == "scenario_create_intent":
                raise OSError(28, "Synthetic progress sink full")

        runner.log = unavailable_log
        with self.assertRaisesRegex(
            self.module.ProvisionError, "scenario_preparation_failed"
        ):
            await runner.run(apply=True)
        self.assertEqual(self.api.attempts, 0)
        self.assertEqual(transport.pending_at_dispatch, [])
        self.assertEqual(json.loads(self.journal.read_text())["operations"], {})
        retry, retry_transport = self.native_runner()
        result = await retry.run(apply=True)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.api.attempts, 2)
        self.assertEqual(len(retry_transport.pending_at_dispatch), 2)
        self.assertTrue(
            all(
                any(row["status"] == "pending" for row in receipt.values())
                for receipt in retry_transport.pending_at_dispatch
            )
        )

    async def test_csrf_failure_before_post_leaves_no_pending_intent(self) -> None:
        runner, transport = self.native_runner()
        transport.preparation_error = True
        with self.assertRaisesRegex(
            self.module.ProvisionError, "scenario_preparation_failed"
        ):
            await runner.run(apply=True)
        self.assertEqual(self.api.attempts, 0)
        self.assertEqual(json.loads(self.journal.read_text())["operations"], {})
        transport.preparation_error = False
        result = await runner.run(apply=True)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.api.attempts, 2)
        self.assertEqual(len(transport.pending_at_dispatch), 2)
        self.assertTrue(
            all(
                any(row["status"] == "pending" for row in receipt.values())
                for receipt in transport.pending_at_dispatch
            )
        )

    async def test_native_preparation_binding_drift_blocks_actual_post(self) -> None:
        for stage in ("csrf_hook", "throttle_hook"):
            with self.subTest(stage=stage):
                runner, transport = self.native_runner()
                original = copy.deepcopy(self.current_binding)
                setattr(
                    transport,
                    stage,
                    lambda: self.current_binding.update(
                        station_revision="changed-in-prelude"
                    ),
                )
                with self.assertRaisesRegex(
                    self.module.ProvisionError, "native_context_changed"
                ):
                    await runner.run(apply=True)
                self.assertEqual(self.api.attempts, 0)
                self.assertEqual(transport.pending_at_dispatch, [])
                self.assertEqual(json.loads(self.journal.read_text())["operations"], {})
                self.current_binding = original

    async def test_preview_does_not_create_or_modify_any_scenario(self) -> None:
        before = copy.deepcopy(self.api.rows)
        result = await self.runner().run(apply=False)
        self.assertEqual(result["status"], "planned")
        self.assertEqual(self.api.rows, before)
        self.assertEqual(self.api.attempts, 0)
        self.assertEqual(len(result["planned"]), 2)

    async def test_successful_retry_reuses_exact_actions_and_preserves_existing_scenarios(
        self,
    ) -> None:
        before = copy.deepcopy(self.api.rows["keep"])
        first = await self.runner().run(apply=True)
        second = await self.runner().run(apply=True)
        self.assertEqual(first["status"], "complete")
        self.assertEqual(second["status"], "complete")
        self.assertEqual(self.api.attempts, 2)
        self.assertEqual(self.api.rows["keep"], before)
        movie = next(row for row in self.api.rows.values() if row["name"] == PHRASE)
        action = movie["steps"][0]["parameters"]["items"][0]
        self.assertEqual(action["id"], "movie-device")
        self.assertEqual(action["value"]["id"], "movie-device")
        self.assertEqual(
            action["value"]["capabilities"],
            [
                {
                    "type": "devices.capabilities.on_off",
                    "state": {"instance": "on", "value": True},
                }
            ],
        )

    async def test_lost_response_is_reconciled_without_a_duplicate_create(self) -> None:
        self.api.lose_response = True
        result = await self.runner().run(apply=True)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.api.attempts, 2)
        self.assertEqual(len(self.api.rows), 3)

    async def test_unresolved_write_stays_pending_on_retry(self) -> None:
        self.api.drop_write = True
        with self.assertRaisesRegex(self.module.ProvisionError, "write_pending"):
            await self.runner().run(apply=True)
        self.api.drop_write = False
        with self.assertRaisesRegex(self.module.ProvisionError, "write_pending"):
            await self.runner().run(apply=True)
        self.assertEqual(self.api.attempts, 1)
        self.assertEqual(set(self.api.rows), {"keep"})

    async def test_conflicting_phrase_is_detected_before_any_creation(self) -> None:
        conflict = existing_scenario()
        conflict["id"] = "conflict"
        conflict["name"] = "Another name"
        conflict["triggers"][0]["trigger"]["value"] = "Запусти сериал на проекторе"
        self.api.rows["conflict"] = conflict
        with self.assertRaisesRegex(self.module.ProvisionError, "scenario_conflict"):
            await self.runner().run(apply=True)
        self.assertEqual(self.api.attempts, 0)
        self.assertEqual(set(self.api.rows), {"keep", "conflict"})

    async def test_missing_exported_device_prevents_partial_provisioning(self) -> None:
        self.api.device_rows = self.api.device_rows[:1]
        with self.assertRaisesRegex(self.module.ProvisionError, "device_not_exported"):
            await self.runner().run(apply=True)
        self.assertEqual(self.api.attempts, 0)

    async def test_duplicate_external_id_is_never_resolved_arbitrarily(self) -> None:
        self.api.device_rows.append(dict(self.api.device_rows[0], id="wrong-duplicate"))
        with self.assertRaisesRegex(
            self.module.ProvisionError, "device_identity_ambiguous"
        ):
            await self.runner().run(apply=True)
        self.assertEqual(self.api.attempts, 0)

    async def test_existing_change_is_reported_instead_of_claiming_preservation(
        self,
    ) -> None:
        self.api.change_existing = True
        with self.assertRaisesRegex(
            self.module.ProvisionError, "preexisting_scenario_changed"
        ):
            await self.runner().run(apply=True)

    async def test_a_journal_cannot_be_reused_for_another_account(self) -> None:
        await self.runner().run(apply=True)
        other = self.module.Provisioner(
            self.api, self.journal, "different-account", lambda *_args, **_kwargs: None
        )
        with self.assertRaisesRegex(
            self.module.ProvisionError, "journal_scope_changed"
        ):
            await other.run(apply=True)
        self.assertEqual(self.api.attempts, 2)

    async def test_exposure_appends_without_losing_existing_devices_or_options(
        self,
    ) -> None:
        before = {
            "filter_source": "config_entry",
            "entry_aliases": False,
            "filter": {
                "include_entities": ["script.netflix_on_projector", "media_player.tv"]
            },
            "pressure_unit": "mmHg",
            "context_user": "owner-user",
        }
        exposure = fake_exposure(self.module, before)
        result = await exposure.run(apply=True)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(
            set(exposure.current["filter"]["include_entities"]),
            {
                "script.netflix_on_projector",
                "media_player.tv",
                *(row["entity_id"] for row in device_binding()["exports"]),
            },
        )
        for key in ("filter_source", "entry_aliases", "pressure_unit", "context_user"):
            self.assertEqual(exposure.current[key], before[key])
        await exposure.run(apply=True)
        self.assertEqual(exposure.writes, 1)

    async def test_complex_filter_is_not_collapsed_to_a_static_include_list(
        self,
    ) -> None:
        exposure = fake_exposure(
            self.module,
            {
                "filter_source": "config_entry",
                "filter": {
                    "include_entities": ["media_player.tv"],
                    "include_domains": ["script"],
                },
            },
        )
        with self.assertRaisesRegex(
            self.module.ProvisionError, "complex_exposure_filter"
        ):
            await exposure.run(apply=True)
        self.assertEqual(exposure.writes, 0)

    async def test_yaml_exposure_mode_is_not_switched_to_config_entry(self) -> None:
        exposure = fake_exposure(self.module, {"filter_source": "yaml"})
        with self.assertRaisesRegex(
            self.module.ProvisionError, "exposure_source_requires"
        ):
            await exposure.run(apply=True)
        self.assertEqual(exposure.writes, 0)

    async def test_concurrent_exposure_change_prevents_overwriting_native_options(
        self,
    ) -> None:
        exposure = fake_exposure(
            self.module,
            {
                "filter_source": "config_entry",
                "filter": {"include_entities": ["media_player.tv"]},
            },
        )
        exposure.concurrent_options = {
            "filter": {"include_entities": ["media_player.tv", "light.owner_added"]}
        }
        with self.assertRaisesRegex(self.module.ProvisionError, "revision_conflict"):
            await exposure.run(apply=True)
        self.assertEqual(exposure.writes, 0)

    async def test_discovered_scripts_do_not_touch_an_existing_complex_filter(
        self,
    ) -> None:
        exposure = fake_exposure(
            self.module,
            {
                "filter_source": "yaml",
                "filter": {"include_domains": ["button"]},
            },
        )
        exposure.control.is_exposed = lambda _entry, _entity: True
        result = await self.module.ensure_exposure(
            self.api, exposure, lambda *_args, **_kwargs: None, apply=True
        )
        self.assertEqual(result["status"], "already_discovered")
        self.assertEqual(exposure.writes, 0)

    async def test_exposure_preview_never_creates_scenarios_or_changes_options(
        self,
    ) -> None:
        self.api.device_rows = []
        exposure = fake_exposure(
            self.module,
            {
                "filter_source": "config_entry",
                "filter": {"include_entities": ["media_player.tv"]},
            },
        )
        result = await self.module.ensure_exposure(
            self.api, exposure, lambda *_args, **_kwargs: None, apply=False
        )
        self.assertEqual(result["status"], "planned")
        self.assertEqual(exposure.writes, 0)
        self.assertEqual(self.api.attempts, 0)

    async def test_unfinished_discovery_cannot_create_partial_voice_actions(
        self,
    ) -> None:
        self.api.device_rows = []
        exposure = fake_exposure(
            self.module,
            {
                "filter_source": "config_entry",
                "filter": {"include_entities": ["media_player.tv"]},
            },
        )
        with self.assertRaisesRegex(
            self.module.ProvisionError, "device_discovery_pending"
        ):
            await self.module.ensure_exposure(
                self.api,
                exposure,
                lambda *_args, **_kwargs: None,
                apply=True,
                polling=(1, 0),
            )
        self.assertEqual(self.api.attempts, 0)

    async def test_missing_or_empty_filter_cannot_be_narrowed_to_only_new_scripts(
        self,
    ) -> None:
        for options in ({}, {"filter": {}}, {"filter": {"include_entities": []}}):
            with self.subTest(options=options):
                exposure = fake_exposure(self.module, options)
                with self.assertRaisesRegex(
                    self.module.ProvisionError, "unrestricted_exposure_requires_review"
                ):
                    await exposure.run(apply=True)
                self.assertEqual(exposure.writes, 0)

    async def test_owner_target_appearing_during_first_create_is_reused(self) -> None:
        phrase = "Запусти сериал на проекторе"
        self.api.appear_during_create = dict(
            self.module.scenario_payload(phrase, "series-device"),
            id="owner-series",
            is_active=True,
        )
        result = await self.runner().run(apply=True)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["scenarios"][phrase], "owner-series")
        self.assertEqual(self.api.attempts, 1)
        await self.runner().run(apply=True)
        self.assertEqual(self.api.attempts, 1)
        journal = __import__("json").loads(self.journal.read_text())
        self.assertIn("owner-series", journal["preexisting"])

    async def test_conflicting_target_appearing_during_create_prevents_second_post(
        self,
    ) -> None:
        phrase = "Запусти сериал на проекторе"
        self.api.appear_during_create = dict(
            self.module.scenario_payload(phrase, "unexpected-device"),
            id="owner-conflict",
            is_active=True,
        )
        with self.assertRaisesRegex(self.module.ProvisionError, "scenario_conflict"):
            await self.runner().run(apply=True)
        self.assertEqual(self.api.attempts, 1)

    async def test_exposure_fake_rejects_wrong_methods_routes_and_fields(self) -> None:
        exposure = fake_exposure(
            self.module,
            {
                "filter_source": "config_entry",
                "filter": {"include_entities": ["media_player.tv"]},
            },
        )
        invalid = [
            ("PATCH", "/incorrect-endpoint", {"entities": [MOVIE]}),
            (
                "POST",
                "/api/config/config_entries/options/flow",
                {"handler": "different-entry"},
            ),
            (
                "POST",
                "/api/config/config_entries/options/flow/unknown",
                {"entities": [MOVIE]},
            ),
        ]
        for method, path, payload in invalid:
            with (
                self.subTest(method=method, path=path),
                self.assertRaises(AssertionError),
            ):
                await exposure.request(method, path, payload)
        self.assertEqual(exposure.writes, 0)

    async def test_foreign_skill_with_correct_aliases_prevents_creation(self) -> None:
        aliases = [row["external_id"] for row in self.api.device_rows]
        for row in self.api.device_rows:
            row["skill_id"] = "foreign-provider-skill"
        self.assertEqual([row["external_id"] for row in self.api.device_rows], aliases)
        with self.assertRaisesRegex(self.module.ProvisionError, "device_not_exported"):
            await self.runner().run(apply=True)
        self.assertEqual(self.api.attempts, 0)
        self.assertFalse(self.journal.exists())

    async def test_foreign_installation_generic_ids_cannot_create_scenarios(
        self,
    ) -> None:
        self.api.device_rows = [
            dict(row, external_id=script, skill_id="foreign-skill")
            for row, (script, _phrase) in zip(
                self.api.device_rows, self.module.TARGETS, strict=True
            )
        ]
        with self.assertRaisesRegex(self.module.ProvisionError, "device_not_exported"):
            await self.runner().run(apply=True)
        self.assertEqual(self.api.attempts, 0)

    async def test_same_shared_provider_with_other_installation_aliases_is_rejected(
        self,
    ) -> None:
        for row in self.api.device_rows:
            row["external_id"] += "_other_installation"
        with self.assertRaisesRegex(self.module.ProvisionError, "device_not_exported"):
            await self.runner().run(apply=True)
        self.assertEqual(self.api.attempts, 0)

    async def test_owner_edit_at_final_server_commit_is_preserved(self) -> None:
        exposure = fake_exposure(
            self.module,
            {
                "filter": {"include_entities": ["light.owner"]},
                "user_id": "initial",
            },
        )
        exposure.concurrent_options = {
            "user_id": "new-owner",
            "filter": {"include_entities": ["light.owner", "switch.just-added"]},
        }
        with self.assertRaisesRegex(self.module.ProvisionError, "revision_conflict"):
            await exposure.run(apply=True)
        self.assertEqual(exposure.current["user_id"], "new-owner")
        self.assertIn(
            "switch.just-added", exposure.current["filter"]["include_entities"]
        )
        self.assertEqual(exposure.writes, 0)

    def test_changed_native_source_is_rejected_before_import(self) -> None:
        root = Path(self.temp.name) / "config"
        source = root / "custom_components/yandex_station/core/yandex_session.py"
        source.parent.mkdir(parents=True)
        source.write_text(
            "raise RuntimeError('must not import an unreviewed adapter')\n"
        )
        with self.assertRaisesRegex(
            self.module.ProvisionError, "native_session_source_changed"
        ):
            self.module.native_session_class(root)

    def test_native_transport_requires_exact_keys_before_applying_values(self) -> None:
        """Reject incomplete or extra transport fields without partially applying them."""
        values = {"domain": "yandex.com", "proxy": "http://private-proxy", "ssl": False}
        for transport in (
            {key: value for key, value in values.items() if key != "ssl"},
            {**values, "extra": "unexpected"},
        ):
            with self.subTest(keys=sorted(transport)):
                native = SimpleNamespace(domain=None, proxy=None, ssl=None)
                with self.assertRaisesRegex(
                    self.module.ProvisionError,
                    "^native_transport_incomplete$",
                ):
                    self.module.configure_native_transport(native, transport)
                self.assertEqual(
                    vars(native), {"domain": None, "proxy": None, "ssl": None}
                )
        native = SimpleNamespace(domain=None, proxy=None, ssl=None)
        self.module.configure_native_transport(native, values)
        self.assertEqual(vars(native), values)

    async def test_binding_drift_during_listing_prevents_first_creation(self) -> None:
        runner = self.runner()
        self.api.on_scenarios = lambda: self.current_binding.update(
            station_revision="changed-during-list"
        )
        with self.assertRaisesRegex(
            self.module.ProvisionError, "native_context_changed"
        ):
            await runner.run(apply=True)
        self.assertEqual(self.api.attempts, 0)
        self.assertEqual(self.api.rows, {"keep": existing_scenario()})

    async def test_binding_drift_after_first_write_prevents_second_creation(
        self,
    ) -> None:
        runner = self.runner()

        def change_after_first_write() -> None:
            if self.api.attempts == 1:
                self.current_binding["native_transport"]["domain"] = "yandex.ru"

        self.api.on_scenarios = change_after_first_write
        with self.assertRaisesRegex(
            self.module.ProvisionError, "native_context_changed"
        ):
            await runner.run(apply=True)
        self.assertEqual(self.api.attempts, 1)
        self.assertEqual(self.api.rows["keep"], existing_scenario())
        operations = json.loads(self.journal.read_text())["operations"]
        self.assertEqual(len(operations), 1)
        self.assertTrue(
            all(row["status"] == "confirmed" for row in operations.values())
        )

    async def test_binding_drift_at_final_readback_never_reports_complete(self) -> None:
        runner = self.runner()

        def change_at_final_readback() -> None:
            if self.api.attempts != 2:
                return
            operations = json.loads(self.journal.read_text())["operations"]
            if len(operations) == 2 and all(
                row["status"] == "confirmed" for row in operations.values()
            ):
                self.current_binding["exports"][0]["installation"] = "changed"

        self.api.on_scenarios = change_at_final_readback
        with self.assertRaisesRegex(
            self.module.ProvisionError, "native_context_changed"
        ):
            await runner.run(apply=True)
        self.assertEqual(self.api.attempts, 2)
        self.assertEqual(self.api.rows["keep"], existing_scenario())

    async def test_missing_context_validator_prevents_cloud_writes(self) -> None:
        runner = self.runner()
        runner.context_check = None
        with self.assertRaisesRegex(
            self.module.ProvisionError, "context_validator_required"
        ):
            await runner.run(apply=True)
        self.assertEqual(self.api.attempts, 0)

    async def test_owner_exposure_removal_blocks_next_post_and_completion(self) -> None:
        for attempted in (1, 2):
            with self.subTest(after_writes=attempted):
                self.api = FakeCloud()
                self.journal = Path(self.temp.name) / f"exposure-{attempted}.json"
                aliases = [row["entity_id"] for row in device_binding()["exports"]]
                exposure = fake_exposure(
                    self.module,
                    {"filter": {"include_entities": ["light.owner", *aliases]}},
                )
                runner = self.runner()
                runner.binding = await exposure.context()
                runner.context_check = exposure.context
                original_revision = runner.binding["revision"]

                def remove_aliases(
                    after_writes: int = attempted, target: Any = exposure
                ) -> None:
                    if self.api.attempts == after_writes:
                        target.entry.options["filter"]["include_entities"] = [
                            "light.owner"
                        ]

                self.api.on_scenarios = remove_aliases
                with self.assertRaisesRegex(
                    self.module.ProvisionError, "native_context_changed"
                ):
                    await runner.run(apply=True)
                self.assertEqual(self.api.attempts, attempted)
                self.assertEqual(self.api.rows["keep"], existing_scenario())
                current = exposure.control.context("entry", "station")
                self.assertNotEqual(current["revision"], original_revision)
                self.assertEqual(current["exposure"]["status"], "planned")
                operations = json.loads(self.journal.read_text())["operations"]
                self.assertEqual(len(operations), attempted)
                self.assertTrue(
                    all(row["status"] == "confirmed" for row in operations.values())
                )

    async def test_own_exposure_cas_revision_can_be_used_for_scenario_creation(
        self,
    ) -> None:
        exposure = fake_exposure(
            self.module, {"filter": {"include_entities": ["light.owner"]}}
        )
        before = await exposure.context()
        result = await exposure.run(apply=True)
        self.assertNotEqual(result["revision"], before["revision"])
        runner = self.runner()
        runner.binding = await exposure.context()
        runner.context_check = exposure.context
        self.assertEqual(runner.binding["revision"], result["revision"])
        self.assertEqual((await runner.run(apply=True))["status"], "complete")
        self.assertEqual(self.api.attempts, 2)
        self.assertEqual(exposure.writes, 1)

    async def test_authoritative_auth_rejection_is_retryable_after_fresh_readback(
        self,
    ) -> None:
        for status in (401, 403):
            with self.subTest(status=status):
                self.api = FakeCloud()
                self.journal = Path(self.temp.name) / f"rejected-{status}.json"
                runner, transport = self.native_runner()
                transport.reject_status = status
                with self.assertRaisesRegex(
                    self.module.ProvisionError, "^scenario_create_rejected$"
                ):
                    await runner.run(apply=True)
                operations = json.loads(self.journal.read_text())["operations"]
                self.assertEqual(len(operations), 1)
                operation = next(iter(operations.values()))
                self.assertEqual(operation["status"], "rejected")
                self.assertEqual(operation["http_status"], status)
                self.assertEqual(transport.released_statuses, [status])
                self.assertEqual(self.api.attempts, 1)
                self.assertEqual(self.api.rows, {"keep": existing_scenario()})
                transport.reject_status = None
                result = await runner.run(apply=True)
                self.assertEqual(result["status"], "complete")
                self.assertEqual(self.api.attempts, 3)
                self.assertEqual(len(self.api.rows), 3)
                self.assertEqual(self.api.rows["keep"], existing_scenario())
                operations = json.loads(self.journal.read_text())["operations"]
                self.assertTrue(
                    all(row["status"] == "confirmed" for row in operations.values())
                )

    async def test_server_failure_stays_pending_and_is_never_reposted(self) -> None:
        runner, transport = self.native_runner()
        transport.reject_status = 500
        with self.assertRaisesRegex(self.module.ProvisionError, "^write_pending$"):
            await runner.run(apply=True)
        operation = next(
            iter(json.loads(self.journal.read_text())["operations"].values())
        )
        self.assertEqual(operation["status"], "pending")
        self.assertEqual(self.api.attempts, 1)
        transport.reject_status = None
        with self.assertRaisesRegex(self.module.ProvisionError, "^write_pending$"):
            await runner.run(apply=True)
        self.assertEqual(self.api.attempts, 1)
        self.assertEqual(self.api.rows, {"keep": existing_scenario()})

    def _use_exported_aliases(self) -> None:
        aliases = [row["entity_id"] for row in self.current_binding["exports"]]
        exposure = fake_exposure(
            self.module,
            {"filter": {"include_entities": ["light.owner", *aliases]}},
        )
        self.current_binding = exposure.control.context("entry", "station")

    def _series_payload(self) -> dict[str, Any]:
        devices = self.module.resolve_devices(
            self.api.device_rows, self.current_binding
        )
        phrase = dict(self.module.TARGETS)[SERIES]
        return self.module.scenario_payload(phrase, devices[SERIES])

    async def test_dispatch_checks_other_target_after_native_preparation(self) -> None:
        self._use_exported_aliases()
        runner, transport = self.native_runner()
        other = dict(self._series_payload(), id="owner-series", is_active=False)

        def appear() -> None:
            self.api.rows["owner-series"] = copy.deepcopy(other)

        transport.csrf_hook = appear
        with self.assertRaisesRegex(
            self.module.ProvisionError, "^scenario_conflict:definition$"
        ):
            await runner.run(apply=True)
        self.assertEqual(self.api.attempts, 0)
        self.assertEqual(transport.pending_at_dispatch, [])
        self.assertEqual(json.loads(self.journal.read_text())["operations"], {})
        self.assertEqual(self.api.rows["owner-series"], other)
        self.assertEqual(self.api.rows["keep"], existing_scenario())

    async def test_dispatch_reuses_other_exact_target_after_preparation(self) -> None:
        self._use_exported_aliases()
        runner, transport = self.native_runner()
        other = dict(self._series_payload(), id="owner-series", is_active=True)

        def appear() -> None:
            self.api.rows["owner-series"] = copy.deepcopy(other)

        transport.csrf_hook = appear
        result = await runner.run(apply=True)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.api.attempts, 1)
        self.assertEqual(self.api.rows["owner-series"], other)
        self.assertEqual(
            result["scenarios"][dict(self.module.TARGETS)[SERIES]], "owner-series"
        )

    async def test_missing_simple_exports_block_creation_and_completion(self) -> None:
        for already_present in (False, True):
            with self.subTest(already_present=already_present):
                self.api = FakeCloud()
                self.journal = Path(self.temp.name) / f"exports-{already_present}.json"
                exposure = fake_exposure(
                    self.module, {"filter": {"include_entities": ["light.owner"]}}
                )
                self.current_binding = exposure.control.context("entry", "station")
                if already_present:
                    devices = self.module.resolve_devices(
                        self.api.device_rows, self.current_binding
                    )
                    for entity, phrase in self.module.TARGETS:
                        payload = self.module.scenario_payload(phrase, devices[entity])
                        self.api.rows[entity] = dict(payload, id=entity, is_active=True)
                with self.assertRaisesRegex(
                    self.module.ProvisionError, "^alias_exposure_incomplete$"
                ):
                    await self.runner().run(apply=True)
                self.assertEqual(self.api.attempts, 0)
                self.assertFalse(self.journal.exists())
                self.assertEqual(exposure.writes, 0)

    async def test_stale_discovery_does_not_skip_simple_exposure_plan(self) -> None:
        for apply in (False, True):
            with self.subTest(apply=apply):
                exposure = fake_exposure(
                    self.module, {"filter": {"include_entities": ["light.owner"]}}
                )
                result = await self.module.ensure_exposure(
                    self.api,
                    exposure,
                    lambda *_args, **_kwargs: None,
                    apply=apply,
                    polling=(1, 0),
                )
                self.assertNotEqual(result["status"], "already_discovered")
                self.assertEqual(exposure.writes, int(apply))
                current = exposure.control.context("entry", "station")
                self.assertEqual(
                    current["exposure"]["status"], "unchanged" if apply else "planned"
                )
                self.assertEqual(self.api.attempts, 0)

    async def test_default_receipt_uses_ignored_backup_directory(self) -> None:
        config = Path(self.temp.name)
        explicit = config / "explicit.json"
        for journal in (None, explicit):
            with self.subTest(explicit=journal is not None):
                args = SimpleNamespace(
                    config_root=config, journal=journal, station_entry=None
                )
                with (
                    patch.object(
                        self.module.importlib,
                        "import_module",
                        return_value=SimpleNamespace(),
                    ),
                    patch.object(
                        self.module,
                        "read_entries",
                        return_value=[
                            {"domain": "yandex_station", "entry_id": "station"}
                        ],
                    ),
                    patch.object(
                        self.module,
                        "exclusive_lock",
                        side_effect=self.module.ProvisionError(
                            "fixture_before_transport"
                        ),
                    ) as lock,
                    self.assertRaisesRegex(
                        self.module.ProvisionError, "^fixture_before_transport$"
                    ),
                ):
                    await self.module.workflow(args, lambda *_args, **_kwargs: None)
                expected = journal or config / "backups/kodi-media-alice/receipt.json"
                lock.assert_called_once_with(expected.with_suffix(".workflow.lock"))

    async def test_stale_complex_discovery_cannot_create_or_complete(self) -> None:
        for domain in ("script", "light"):
            for complete in (False, True):
                with self.subTest(domain=domain, complete=complete):
                    self.api = FakeCloud()
                    self.journal = (
                        Path(self.temp.name) / f"complex-{domain}-{complete}.json"
                    )
                    exposure = fake_exposure(
                        self.module, {"filter": {"include_domains": [domain]}}
                    )
                    self.current_binding = exposure.control.context("entry", "station")
                    if complete:
                        devices = self.module.resolve_devices(
                            self.api.device_rows, self.current_binding
                        )
                        for entity, phrase in self.module.TARGETS:
                            payload = self.module.scenario_payload(
                                phrase, devices[entity]
                            )
                            self.api.rows[entity] = dict(
                                payload, id=entity, is_active=True
                            )
                    before = copy.deepcopy(self.api.rows)
                    with self.assertRaisesRegex(
                        self.module.ProvisionError, "^alias_exposure_incomplete$"
                    ):
                        await self.runner().run(apply=True)
                    self.assertEqual(self.api.rows, before)
                    self.assertEqual(self.api.attempts, 0)
                    self.assertEqual(exposure.writes, 0)
                    self.assertFalse(self.journal.exists())

    async def test_unloaded_native_filter_blocks_cached_discovery(self) -> None:
        exposure = fake_exposure(
            self.module, {"filter": {"include_domains": ["button"]}}
        )
        exposure.control.is_exposed = lambda _entry, _entity: False
        self.current_binding = exposure.control.context("entry", "station")
        with self.assertRaisesRegex(
            self.module.ProvisionError, "^alias_exposure_incomplete$"
        ):
            await self.runner().run(apply=True)
        self.assertEqual(self.api.attempts, 0)
        self.assertEqual(exposure.writes, 0)

    async def test_native_exposure_loss_blocks_dispatch_and_completion(self) -> None:
        for after_writes in (0, 2):
            with self.subTest(after_writes=after_writes):
                self.api = FakeCloud()
                self.current_binding = device_binding()
                self.journal = Path(self.temp.name) / f"native-loss-{after_writes}.json"

                def unload(after_writes=after_writes) -> None:
                    if self.api.attempts >= after_writes:
                        self.current_binding["aliases_exposed"] = False

                self.api.on_scenarios = unload
                with self.assertRaisesRegex(
                    self.module.ProvisionError, "^alias_exposure_incomplete$"
                ):
                    await self.runner().run(apply=True)
                self.assertEqual(self.api.attempts, after_writes)

    async def test_simple_exposure_waits_for_native_filter_reload(self) -> None:
        exposure = fake_exposure(
            self.module, {"filter": {"include_entities": ["light.owner"]}}
        )
        configured = exposure.control.is_exposed
        exposure.control.is_exposed = lambda _entry, _entity: False
        with self.assertRaisesRegex(
            self.module.ProvisionError, "^device_discovery_pending$"
        ):
            await self.module.ensure_exposure(
                self.api,
                exposure,
                lambda *_args, **_kwargs: None,
                apply=True,
                polling=(1, 0),
            )
        self.assertEqual(exposure.writes, 1)
        exposure.control.is_exposed = configured
        result = await self.module.ensure_exposure(
            self.api,
            exposure,
            lambda *_args, **_kwargs: None,
            apply=True,
            polling=(1, 0),
        )
        self.assertEqual(result["status"], "already_discovered")
        self.assertEqual(exposure.writes, 1)
        self.assertEqual(self.api.attempts, 0)

    async def test_literal_complete_payloads_have_only_two_exact_voice_actions(
        self,
    ) -> None:
        await self.runner().run(apply=True)
        self.assertEqual(set(self.api.rows), {"keep", "new-1", "new-2"})
        for sid, phrase, device in (
            ("new-1", "Запусти фильм на проекторе", "movie-device"),
            ("new-2", "Запусти сериал на проекторе", "series-device"),
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(
                    self.api.rows[sid],
                    {
                        "id": sid,
                        "is_active": True,
                        "name": phrase,
                        "icon": "home",
                        "triggers": [
                            {
                                "trigger": {
                                    "type": "scenario.trigger.voice",
                                    "value": phrase,
                                }
                            }
                        ],
                        "steps": [
                            {
                                "type": "scenarios.steps.actions.v2",
                                "parameters": {
                                    "items": [
                                        {
                                            "id": device,
                                            "type": "step.action.item.device",
                                            "value": {
                                                "id": device,
                                                "item_type": "device",
                                                "capabilities": [
                                                    {
                                                        "type": "devices.capabilities.on_off",
                                                        "state": {
                                                            "instance": "on",
                                                            "value": True,
                                                        },
                                                    }
                                                ],
                                            },
                                        }
                                    ]
                                },
                            }
                        ],
                    },
                )

    async def test_observed_other_target_remains_protected_across_ha_await(
        self,
    ) -> None:
        for replace in (False, True):
            with self.subTest(replace=replace):
                self.api = FakeCloud()
                self.journal = Path(self.temp.name) / f"observed-{replace}.json"
                self.current_binding = device_binding()
                runner, transport = self.native_runner()
                other = dict(self._series_payload(), id="owner-series", is_active=True)

                def appear(other=other) -> None:
                    self.api.rows["owner-series"] = copy.deepcopy(other)

                transport.csrf_hook = appear
                protected = []

                async def context(
                    protected=protected, replace=replace, other=other
                ) -> dict[str, Any]:
                    if "owner-series" in self.api.rows and self.api.attempts == 0:
                        journal = json.loads(self.journal.read_text())
                        protected.append(journal["preexisting"].get("owner-series"))
                        del self.api.rows["owner-series"]
                        if replace:
                            self.api.rows["replacement"] = dict(other, id="replacement")
                    return copy.deepcopy(self.current_binding)

                runner.context_check = context
                with self.assertRaisesRegex(
                    self.module.ProvisionError, "^preexisting_scenario_changed$"
                ):
                    await runner.run(apply=True)
                self.assertEqual(
                    protected, [self.module.digest(self.module.semantic(other))]
                )
                self.assertEqual(self.api.attempts, 1)
                self.assertEqual("replacement" in self.api.rows, replace)
                self.assertNotIn("owner-series", self.api.rows)
                journal = json.loads(self.journal.read_text())
                self.assertEqual(set(journal["operations"]), {PHRASE})
                self.assertIn("owner-series", journal["preexisting"])

    async def test_rejected_target_observed_during_prepare_stays_owner_protected(
        self,
    ) -> None:
        runner, transport = self.native_runner()
        transport.reject_status = 403
        with self.assertRaisesRegex(
            self.module.ProvisionError, "^scenario_create_rejected$"
        ):
            await runner.run(apply=True)
        rejected = json.loads(self.journal.read_text())["operations"][PHRASE]
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(self.api.attempts, 1)
        devices = self.module.resolve_devices(
            self.api.device_rows, self.current_binding
        )
        owner = dict(
            self.module.scenario_payload(PHRASE, devices[MOVIE]),
            id="owner-movie",
            is_active=True,
        )
        transport.reject_status = None

        def appear() -> None:
            self.api.rows["owner-movie"] = copy.deepcopy(owner)
            transport.csrf_hook = None

        transport.csrf_hook = appear
        protected = []

        async def context() -> dict[str, Any]:
            if "owner-movie" in self.api.rows:
                journal = json.loads(self.journal.read_text())
                protected.append(journal["preexisting"].get("owner-movie"))
                del self.api.rows["owner-movie"]
            return copy.deepcopy(self.current_binding)

        runner.context_check = context
        with self.assertRaisesRegex(
            self.module.ProvisionError, "^preexisting_scenario_changed$"
        ):
            await runner.run(apply=True)
        self.assertEqual(protected, [self.module.digest(self.module.semantic(owner))])
        self.assertEqual(self.api.attempts, 1)
        self.assertEqual(self.api.rows, {"keep": existing_scenario()})
        saved = json.loads(self.journal.read_text())
        self.assertEqual(saved["operations"][PHRASE], rejected)
        self.assertEqual(set(saved["operations"]), {PHRASE})
        self.assertIn("owner-movie", saved["preexisting"])
        with self.assertRaisesRegex(
            self.module.ProvisionError, "^preexisting_scenario_changed$"
        ):
            await runner.run(apply=True)
        self.assertEqual(self.api.attempts, 1)
        self.assertEqual(self.api.rows, {"keep": existing_scenario()})
        self.assertEqual(json.loads(self.journal.read_text()), saved)


if __name__ == "__main__":
    unittest.main()
