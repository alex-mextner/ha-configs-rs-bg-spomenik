# Copyright (C) 2026 alex-mextner
"""Exercise concrete phone bridge registration without touching real appliances."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from phone_endpoint_fixture import Endpoints
from phone_installation_fixture import install_dependencies
from test_phone_coordinator import Native, Power

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_youtube_cast as cast  # noqa: E402 - standalone discovery
import ha_youtube_cast_backend as backend  # noqa: E402 - standalone discovery
import ha_youtube_cast_bridge as bridge  # noqa: E402 - standalone discovery
from ha_youtube_cast_runtime import write_private_json  # noqa: E402


class Controller:
    """Expose only the requested public cancellation contract."""

    def __init__(self) -> None:
        self.identity = "original-preparation"
        self.cancelled = []
        self.starts = []

    def preparation_identity(self) -> str | None:
        return self.identity

    def cancel_preparation(self, expected) -> None:
        self.cancelled.append(expected)
        if expected == self.identity:
            self.identity = None

    def delivery_identities(self) -> list:
        return []

    def start(self, payload) -> dict:
        self.starts.append(payload)
        return {"state": "pending"}


class PhoneBridgeTests(unittest.TestCase):
    """Wire real backend/coordinator/routes while replacing device transports."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="phone-bridge-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.native, self.power, self.controller = Native(), Power(), Controller()
        self.legacy = Mock(return_value={"state": "pending"})
        self.endpoints = Endpoints(self.native.rpc, lambda: self.controller)
        self.host = {
            "CONFIG_DIR": self.directory,
            "RpcNotDispatchedError": cast.CastRejected,
            "_fireplace_endpoints": self.endpoints,
            "kodi_fireplace": self.legacy,
            "ROUTES": {("POST", "/kodi/fireplace"): self.legacy},
            "BODY_ROUTES": {("POST", "/kodi/fireplace")},
            "QUERY_ROUTES": set(),
        }
        self.dependency_manifest = install_dependencies(self.directory)
        self.binding = bridge.install_routes(
            self.host,
            power_factory=lambda _token: self.power,
            dependency_home=self.directory,
            dependency_manifest=self.dependency_manifest,
        )
        self.request = cast.CastRequest(
            str(uuid4()), str(uuid4()), "b" * 64, "L_LUpnjgPso", 0.0
        )

    def configure(self) -> None:
        write_private_json(
            self.directory / "youtube-cast-host.json", {"version": 1, "enabled": True}
        )
        path = self.directory / "ha-token"
        path.write_text("synthetic-token", encoding="utf-8")
        path.chmod(0o600)

    def bound(self) -> backend.HostBackend:
        self.configure()
        self.assertTrue(self.binding.capabilities()["ready"])
        return self.binding.backend()

    def test_unconfigured_receiver_has_no_native_or_power_side_effect(self) -> None:
        self.assertFalse(self.binding.capabilities()["ready"])
        self.host["ROUTES"][("POST", "/kodi/fireplace")]({"action": "start"})
        self.legacy.assert_called_once_with({"action": "start"})
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.power.calls, [])

    def test_missing_public_cancel_seam_cannot_report_ready(self) -> None:
        self.configure()
        self.controller = object()
        self.assertFalse(self.binding.capabilities()["ready"])
        with self.assertRaises(cast.CastRejected):
            self.binding.action({"action": "start", "request": asdict(self.request)})
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.power.calls, [])

    def test_configured_capabilities_do_not_poll_kodi_or_home_assistant(self) -> None:
        self.bound()
        self.assertTrue(self.binding.capabilities()["ready"])
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.power.calls, [])
        self.assertEqual(self.controller.cancelled, [])

    def test_explicit_phone_play_uses_shared_guard_and_existing_rpc(self) -> None:
        actual = self.bound()
        tasks = []
        actual.launch = tasks.append
        actual.prepare = lambda request, *_args: {
            "file": backend.manifest_url(request.request_id),
            "open_file": backend.adapter_url(request.request_id),
        }
        result = self.binding.action(
            {"action": "start", "request": asdict(self.request)}
        )
        self.assertEqual(result["phase"], "pending")
        self.assertEqual(self.native.actors(), [])
        self.assertEqual(self.controller.cancelled, ["original-preparation"])
        self.assertEqual(len(tasks), 1)
        tasks.pop()()
        self.assertEqual(self.power.calls.count("wake"), 1)
        self.assertEqual([name for name, _ in self.native.actors()], ["Player.Open"])

    def test_new_phone_admission_fences_old_fireplace_actors(self) -> None:
        actual = self.bound()
        actual.launch = lambda _task: None
        self.power.value = replace(
            self.power.value, display_on=True, kodi_on=True, last_on=True
        )
        self.binding.fireplace({"action": "start", "request_id": "fireplace-current"})
        self.binding.action({"action": "start", "request": asdict(self.request)})
        with self.assertRaises(cast.CastRejected):
            self.endpoints.media_rpc(
                "Player.Open", {"item": {"file": "old-fireplace"}}, time.monotonic() + 5
            )
        self.assertEqual(self.native.actors(), [])

    def test_new_fireplace_admission_cancels_only_pending_phone(self) -> None:
        actual = self.bound()
        tasks = []
        actual.launch = tasks.append
        self.binding.action({"action": "start", "request": asdict(self.request)})
        self.power.value = replace(
            self.power.value, display_on=True, kodi_on=True, last_on=True
        )
        self.binding.fireplace({"action": "start", "request_id": "new-fireplace"})
        tasks.pop()()
        self.assertEqual(actual.observe(self.request).phase, "failed")
        self.assertEqual(self.native.actors(), [])
        self.legacy.assert_called_once_with(
            {"action": "start", "request_id": "new-fireplace"}
        )

    def test_bad_fireplace_payload_does_not_admit_media_intent(self) -> None:
        self.bound()
        with self.assertRaises(cast.CastRejected):
            self.binding.fireplace({"action": "start", "unexpected": True})
        self.assertEqual(self.power.calls, [])
        self.assertFalse((self.directory / "media-intent.json").exists())
        self.legacy.assert_not_called()

    def test_disabled_config_never_creates_backend(self) -> None:
        write_private_json(
            self.directory / "youtube-cast-host.json", {"version": 1, "enabled": False}
        )
        self.assertFalse(self.binding.capabilities()["ready"])
        with self.assertRaises(cast.CastRejected):
            self.binding.backend()
        self.assertFalse((self.directory / "youtube-cast").exists())

    def test_failed_airplay_shutdown_still_closes_phone_backend(self) -> None:
        actual = self.bound()
        actual.close = Mock()
        self.binding.airplay.close = Mock(
            side_effect=OSError("synthetic journal failure")
        )
        with self.assertLogs(bridge.LOG, level="WARNING"):
            self.binding.close()
        actual.close.assert_called_once_with()
