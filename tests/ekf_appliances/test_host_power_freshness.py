"""Read native HDMI freshness at the real manual playback boundary."""

# Existing fixtures use unittest and nonpackage discovery.
# ruff: noqa: INP001, PT009, PT027
from __future__ import annotations

import ast
import asyncio
import copy
import io
import json
import runpy
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import CodeType, FunctionType, SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).parent
HOST = runpy.run_path(str(FIXTURES / "test_host_media_power_guard.py"))
WAKE = runpy.run_path(str(FIXTURES / "test_power_wake_response.py"))
NATIVE = WAKE["NATIVE"]
JsonObject = dict[str, Any]


def native_body(
    filename: str, name: str, namespace: JsonObject, *, class_name: str | None = None
) -> Callable:
    """Compile the actual named function body without importing HA or running setup."""
    path = ROOT / "custom_components/ekf_appliances" / filename
    tree = ast.parse(path.read_text())
    body = tree.body
    if class_name:
        body = next(
            node.body
            for node in body
            if isinstance(node, ast.ClassDef) and node.name == class_name
        )
    function = next(
        node
        for node in body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )
    module = compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec")
    code = next(
        value
        for value in module.co_consts
        if isinstance(value, CodeType) and value.co_name == name
    )
    return FunctionType(code, namespace)


class PowerFreshnessTests(unittest.TestCase):
    """Use real native observations, host transport, and the manual play route."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.harness_type = HOST["PlaybackCancellationTests"]
        cls.harness_type.setUpClass()
        cls.host = cls.harness_type.host
        cls.real_new_guard = staticmethod(cls.host._new_power_guard)

    def setUp(self) -> None:
        self.harness = self.harness_type()
        self.addCleanup(self.harness.doCleanups)
        self.harness.setUp()
        self.power = self.host._power_module
        self.now = datetime(2026, 11, 15, tzinfo=UTC)
        self.hdmi = SimpleNamespace(state="on", attributes={}, last_reported=self.now)
        self.player_on = True
        self.player_reads = []
        self.physical_calls = []
        self.requests = []
        self.native_results = []
        self.bad_response = None
        self.hass = SimpleNamespace(
            states=SimpleNamespace(
                get=lambda entity: (
                    self.hdmi
                    if entity == "binary_sensor.projector_hdmi_connected"
                    else None
                )
            )
        )
        observed = native_body(
            "paired_media.py",
            "observed_boolean",
            {"dt_util": SimpleNamespace(utcnow=lambda: self.now)},
        )

        async def command(target: object) -> None:
            self.physical_calls.append(target)

        def read_player() -> bool | None:
            self.player_reads.append(self.player_on)
            return self.player_on

        self.pair = NATIVE.PowerPair(
            "Offline native projector",
            NATIVE.PowerEndpoint(
                lambda: observed(
                    self.hass,
                    "binary_sensor.projector_hdmi_connected",
                    max_age=12,
                ),
                command,
            ),
            NATIVE.PowerEndpoint(read_player, command),
        )
        asyncio.run(self._completed_on())
        self.addCleanup(lambda: asyncio.run(self.pair.close()))
        self.player_reads.clear()
        self.revision = self.pair.intent_revision
        self.cached_projector = {
            "state": "idle",
            "attributes": {
                "power_intent_revision": self.revision,
                "last_power_intent": True,
                "power_sync_target": None,
                "power_sync_error": None,
            },
        }
        self.cached_hdmi = {"state": "on"}
        self.harness.payload["expected_power_intent_revision"] = self.revision
        self.harness.controller.catalog.select.return_value = self.harness.selected
        self.harness.controller.catalog.has_ready_selection.return_value = True
        self.host._new_power_guard.side_effect = self.real_new_guard
        for target, name, value in (
            (self.host, "KODI_MEDIA_ENABLED", True),
            (self.power, "_token", Mock(return_value="synthetic-token")),
            (
                self.power.urllib.request,
                "build_opener",
                Mock(return_value=Mock(open=Mock(side_effect=self._open))),
            ),
        ):
            guard = patch.object(target, name, value)
            guard.start()
            self.addCleanup(guard.stop)

    async def _completed_on(self) -> None:
        self.pair.start()
        await self.pair.request(target=True)

    def _native_result(self, body: JsonObject) -> JsonObject:
        handler = native_body(
            "media_player.py",
            "async_read_power_readiness",
            {"HomeAssistantError": WAKE["PowerError"]},
            class_name="ProjectorMediaPlayer",
        )
        entity = SimpleNamespace(
            runtime=SimpleNamespace(projector_power_pair=self.pair)
        )
        result = asyncio.run(
            handler(entity, expected_revision=body.get("expected_revision"))
        )
        self.native_results.append(copy.deepcopy(result))
        return {
            "changed_states": [],
            "service_response": {"media_player.projector": result},
        }

    def _open(self, request: Any, *, timeout: float) -> io.BytesIO:
        self.assertEqual(timeout, 2)
        self.requests.append(request)
        if request.get_method() == "GET":
            value = (
                self.cached_hdmi
                if request.full_url.endswith("projector_hdmi_connected")
                else self.cached_projector
            )
            return io.BytesIO(json.dumps(value).encode())
        self.assertEqual(
            request.full_url,
            "http://127.0.0.1:8123/api/services/"
            "ekf_appliances/read_power_readiness?return_response",
        )
        self.assertEqual(request.get_method(), "POST")
        body = json.loads(request.data)
        self.assertEqual(body["entity_id"], "media_player.projector")
        value = self.bad_response or self._native_result(body)
        return io.BytesIO(json.dumps(value).encode())

    def _manual(self) -> JsonObject:
        return self.host.kodi_play_path({"path": str(self.harness.file)})

    def _assert_no_physical_requests(self) -> None:
        self.assertEqual(self.physical_calls, [])
        self.assertEqual(self.player_reads, [])
        self.assertEqual(self.pair.intent_revision, self.revision)
        self.assertIsNone(self.pair.target)

    def test_stalled_polling_rejects_cached_ready_manual_route(self) -> None:
        """A cached ready REST reply cannot authorize even the startup phase."""
        self.now += timedelta(seconds=13)
        with self.assertRaisesRegex(self.host.MediaError, "projector_not_ready"):
            self._manual()
        self.host.start_kodi.assert_not_called()
        self.harness.assert_not_opened()
        self._assert_no_physical_requests()

    def test_polling_stalls_during_refresh_before_player_open(self) -> None:
        """Recheck live freshness at the final guarded Open boundary."""
        self.harness.controller.refresh_for_playback.side_effect = lambda _deadline: (
            setattr(self, "now", self.now + timedelta(seconds=13))
        )
        with self.assertRaisesRegex(self.host.MediaError, "projector_not_ready"):
            self._manual()
        self.host.start_kodi.assert_called_once()
        self.harness.assert_not_opened()
        self._assert_no_physical_requests()

    def test_fresh_unchanged_poll_works_with_old_cached_state_and_player_unknown(
        self,
    ) -> None:
        """Use the in-memory report clock without requiring Kodi already on."""
        cached = copy.deepcopy(self.cached_projector)
        self.now += timedelta(seconds=90)
        self.hdmi.last_reported = self.now
        self.player_on = None
        result = self._manual()
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(self.cached_projector, cached)
        self.assertTrue(self.native_results)
        bodies = [json.loads(request.data) for request in self.requests]
        self.assertNotIn("expected_revision", bodies[0])
        self.assertTrue(
            all(body["expected_revision"] == self.revision for body in bodies[1:])
        )
        self._assert_no_physical_requests()

    def test_exact_revision_refuses_newer_off_without_cached_state_fallback(
        self,
    ) -> None:
        """The response's current revision, rather than cached attributes, wins."""
        self.pair._intent_sequence += 1
        self.pair.last_intent = False
        with self.assertRaisesRegex(self.host.MediaError, "power_intent_changed"):
            self.host.kodi_media_play(self.harness.payload)
        self.host.start_kodi.assert_not_called()
        self.harness.assert_not_opened()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(
            json.loads(self.requests[0].data)["expected_revision"], self.revision
        )
        self.assertEqual(self.physical_calls, [])

    def test_unknown_source_version_or_envelope_never_falls_back_to_rest(
        self,
    ) -> None:
        """An absent or incompatible native response is not a ready projector."""
        valid = {
            "source": "ekf_appliances.projector",
            "version": 1,
            "revision": self.revision,
            "ready": True,
        }
        variants = [
            {
                "service_response": {
                    "media_player.projector": {**valid, "source": "other"}
                }
            },
            {"service_response": {"media_player.projector": {**valid, "version": 2}}},
            {
                "service_response": {
                    "media_player.projector": {**valid, "version": True}
                }
            },
            {"service_response": {"media_player.projector": {**valid, "ready": 1}}},
            {"service_response": valid},
        ]
        for body in variants:
            with self.subTest(body=body):
                self.bad_response = body
                with self.assertRaisesRegex(
                    self.power.PowerGuardError, "power_state_unavailable"
                ):
                    self.power.ProjectorPowerGuard(self.revision).check()
        self.assertTrue(
            all(request.get_method() == "POST" for request in self.requests)
        )
        self.assertEqual(self.physical_calls, [])

    def test_native_probe_preserves_loopback_redirect_proxy_and_byte_bounds(
        self,
    ) -> None:
        """No extra endpoint, credential forwarding, or unbounded response."""
        self.power.ProjectorPowerGuard(self.revision).check()
        request = self.requests[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-token")
        build = self.power.urllib.request.build_opener
        self.assertEqual(build.call_args.args[0].proxies, {})
        self.assertIsNone(
            build.call_args.args[1].redirect_request(
                request, None, 302, "Found", {}, "https://example.invalid"
            )
        )
        self.bad_response = {"padding": "x" * (self.power.MAX_STATE_BYTES + 1)}
        with self.assertRaisesRegex(
            self.power.PowerGuardError, "power_state_unavailable"
        ):
            self.power.ProjectorPowerGuard(self.revision).check()
        self._assert_no_physical_requests()

    def test_same_revision_off_target_or_error_refuses_fresh_manual_route(
        self,
    ) -> None:
        """Current revision and fresh display cannot override native intent state."""
        states = (
            ("last_intent", False),
            ("target", False),
            ("last_error", "synthetic synchronization failure"),
        )
        for name, value in states:
            with self.subTest(state=name), patch.object(self.pair, name, value):
                self.requests.clear()
                self.native_results.clear()
                with self.assertRaisesRegex(
                    self.host.MediaError, "projector_not_ready"
                ):
                    self._manual()
                self.assertTrue(self.native_results)
                self.assertTrue(
                    all(
                        row["revision"] == self.revision and row["ready"] is False
                        for row in self.native_results
                    )
                )
                self.assertEqual(self.pair.intent_revision, self.revision)
                self.assertEqual(getattr(self.pair, name), value)
                self.assertEqual(self.hdmi.state, "on")
                self.assertEqual(self.hdmi.last_reported, self.now)
                self.host.start_kodi.assert_not_called()
                self.harness.assert_not_opened()
                self.assertEqual(self.physical_calls, [])
                self.assertEqual(self.player_reads, [])
