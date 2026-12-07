# Copyright (C) 2026 alex-mextner
"""Join the actual fireplace controller, shared bridge and phone backend in CI."""

from __future__ import annotations

import hashlib
import json
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

# Standalone discovery must find the same sibling modules as full discovery.
HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))

import ha_kodi_youtube_manifest as manifest  # noqa: E402
import ha_youtube_cast as cast  # noqa: E402
import ha_youtube_cast_backend as backend  # noqa: E402
import ha_youtube_cast_bridge as bridge  # noqa: E402
import test_phone_coordinator as shared_fixture  # noqa: E402
import test_rotation as rotation_fixture  # noqa: E402
from ha_youtube_cast_runtime import write_private_json  # noqa: E402
from phone_endpoint_fixture import Endpoints  # noqa: E402
from phone_installation_fixture import install_dependencies  # noqa: E402
from source_fixtures import reviewed  # noqa: E402


class Kodi(rotation_fixture.Kodi):
    """Retain native RPC schemas while adding AV evidence to the old fixture."""

    def rpc(self, method, params, deadline) -> Any:
        if method == "Application.GetProperties":
            return {"volume": 80, "muted": False}
        if method == "Player.Open" and "repeat" in params.get("options", {}):
            self.repeat = params["options"]["repeat"]
        result = super().rpc(method, params, deadline)
        if method == "Player.GetProperties":
            result.update(
                currentvideostream={"width": 1920, "height": 1080, "codec": "h264"},
                currentaudiostream={"codec": "aac", "channels": 2},
            )
        return result


class RealFireplacePhoneTests(rotation_fixture.FixtureBase):
    """Prove ownership transitions through the real production components."""

    def setUp(self) -> None:
        super().setUp()
        self.kodi = Kodi()
        self.power = shared_fixture.Power()
        self.power.value = replace(
            self.power.value, display_on=True, kodi_on=True, last_on=True
        )
        self.sources = []
        for index in range(2):
            path = self.root / f"source-{index}.webm"
            path.write_bytes(f"source-{index}".encode())
            self.sources.append(
                {
                    "id": f"local-{index}",
                    "kind": "local",
                    "path": str(path),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "title": path.name,
                }
            )
        self.sources = [reviewed(source) for source in self.sources]
        self.current_controller = None
        self.endpoints = Endpoints(self.kodi.rpc, self.fireplace)
        self.host = {
            "CONFIG_DIR": self.root,
            "FireplaceError": rotation_fixture.fireplace.FireplaceError,
            "RpcNotDispatchedError": rotation_fixture.fireplace.RpcNotDispatchedError,
            "_fireplace_endpoints": self.endpoints,
            "kodi_fireplace": self.fireplace_action,
            "ROUTES": {},
            "BODY_ROUTES": set(),
            "QUERY_ROUTES": set(),
        }
        self.dependency_manifest = install_dependencies(self.root)
        self.binding = bridge.install_routes(
            self.host,
            power_factory=lambda _token: self.power,
            dependency_home=self.root,
            dependency_manifest=self.dependency_manifest,
        )
        write_private_json(
            self.root / "youtube-cast-host.json", {"version": 1, "enabled": True}
        )
        token = self.root / "ha-token"
        token.write_text("synthetic-token")
        token.chmod(0o600)
        self.phone = self.binding.backend()
        self.jobs = []
        self.phone.launch = self.jobs.append
        self.phone.prepare = lambda request, *_args: {
            "file": backend.manifest_url(request.request_id),
            "open_file": backend.adapter_url(request.request_id),
        }
        self.request = cast.CastRequest(
            str(uuid4()), str(uuid4()), "f" * 64, "L_LUpnjgPso", 0.0
        )

    def fireplace(self) -> Any:
        if self.current_controller is None:
            self.current_controller = rotation_fixture.fireplace.FireplaceController(
                self.endpoints.media_rpc,
                self.root / "owner.json",
                sources=self.sources,
                auto_monitor=False,
                operation_timeout=3,
                poll_interval=0.01,
                progress_interval=0.02,
                chooser=lambda _rows: None,
            )
            self.controllers.append(self.current_controller)
        return self.current_controller

    def fireplace_action(self, payload) -> dict:
        return self.fireplace().start(payload["request_id"])

    def start_fireplace(self, identity: str) -> dict:
        return self.binding.fireplace({"action": "start", "request_id": identity})

    def native_event(self, controller, kind: str) -> dict[str, Any]:
        active = controller._active
        return {
            "event": kind,
            "event_id": str(uuid4()),
            "attempt_id": active["attempt_id"],
            "file_hash": active["file_hash"],
            "occurred_at": time.time(),
            "duration_seconds": 3154,
        }

    def deliver_event(self, controller, payload) -> None:
        controller.native_event(payload)
        controller._drain_events()

    def test_real_natural_advance_retains_intent_and_settles_exact_generation(
        self,
    ) -> None:
        self.start_fireplace("human-intent")
        controller = self.fireplace()
        self.deliver_event(controller, self.native_event(controller, "started"))
        previous = controller._active["request_id"]
        ended = self.native_event(controller, "ended")
        self.kodi.file, self.kodi.speed = None, 0
        self.deliver_event(controller, ended)
        self.assertEqual(controller.status()["source_id"], "local-1")
        journal = self.binding.coordinator.record["deliveries"]
        self.assertEqual(len(journal), 1)
        self.assertEqual(journal[0]["request"]["intent_id"], "human-intent")
        self.assertNotEqual(journal[0]["request"]["request_id"], previous)
        self.assertEqual(
            sum(method == "Player.Open" for method, _ in self.kodi.calls), 2
        )
        self.assertFalse(any(method == "Player.Stop" for method, _ in self.kodi.calls))

    def test_phone_admission_prevents_late_fireplace_natural_advance(self) -> None:
        self.start_fireplace("human-intent")
        controller = self.fireplace()
        self.deliver_event(controller, self.native_event(controller, "started"))
        ended = self.native_event(controller, "ended")
        self.binding.action({"action": "start", "request": asdict(self.request)})
        self.kodi.calls.clear()
        self.kodi.file, self.kodi.speed = None, 0
        try:
            self.deliver_event(controller, ended)
        except rotation_fixture.fireplace.FireplaceError as error:
            self.assertNotIn(str(error), {"open_unconfirmed", "start_unconfirmed"})
        self.assertEqual(self.binding.coordinator.record["owner"], "cast")
        self.assertFalse(
            any(
                method in {"Player.Open", "Player.Stop"}
                for method, _ in self.kodi.calls
            )
        )

    def test_phone_prepare_failure_preserves_real_fireplace_repeat_and_file(
        self,
    ) -> None:
        self.assertEqual(self.start_fireplace("first")["state"], "playing")
        before = self.kodi.file
        self.kodi.calls.clear()

        def failed_prepare(*_args: Any) -> None:
            message = "fixture provider unavailable"
            raise RuntimeError(message)

        self.phone.prepare = failed_prepare
        self.binding.action({"action": "start", "request": asdict(self.request)})
        self.jobs.pop()()
        self.assertEqual(self.kodi.file, before)
        self.assertEqual(self.kodi.repeat, "off")
        self.assertFalse(
            any(
                name in {"Player.Open", "Player.Stop", "Player.SetRepeat"}
                for name, _ in self.kodi.calls
            )
        )
        self.assertEqual(self.phone.observe(self.request).phase, "failed")

    def test_real_fireplace_to_phone_preserves_source_proof_and_disables_old_loop(
        self,
    ) -> None:
        self.start_fireplace("first")
        self.kodi.repeat = "one"
        self.binding.action({"action": "start", "request": asdict(self.request)})
        self.jobs.pop()()
        self.kodi.started -= 1
        self.assertEqual(self.phone.observe(self.request).phase, "pending")
        self.kodi.started -= 1
        actual = self.phone.observe(self.request)
        self.assertEqual(actual.phase, "playing")
        self.assertEqual(actual.proof.request_id, self.request.request_id)
        self.assertEqual(actual.proof.file_sha256, backend.digest(self.kodi.file))
        self.assertEqual(self.kodi.repeat, "off")
        self.kodi.calls.clear()
        self.fireplace().observe()
        self.assertEqual(self.kodi.repeat, "off")
        self.assertFalse(
            any(
                name in {"Player.Stop", "Player.Open", "Player.SetRepeat"}
                for name, _ in self.kodi.calls
            )
        )

    def test_new_real_fireplace_start_fences_queued_phone_preparation(self) -> None:
        self.start_fireplace("first")
        self.binding.action({"action": "start", "request": asdict(self.request)})
        proof = self.start_fireplace("newer-fireplace")
        self.assertEqual(proof["state"], "playing")
        native = self.kodi.file
        self.kodi.calls.clear()
        self.jobs.pop()()
        self.assertEqual(self.phone.observe(self.request).phase, "failed")
        self.assertEqual(self.kodi.file, native)
        self.assertFalse(
            any(
                name in {"Player.Open", "Player.Stop", "Player.SetRepeat"}
                for name, _ in self.kodi.calls
            )
        )

    def prepared_manifest(self, source, _deadline) -> dict[str, str]:
        state = self.root / "youtube"
        attempt = json.loads((state / "current-request.json").read_text())["request_id"]
        self.captured_preparation = self.fireplace().preparation_identity()
        directory = state / "requests" / attempt
        directory.mkdir(parents=True)
        media = directory / "manifest.mpd"
        payload = ("<MPD><!--" + source["id"] + "--></MPD>").encode()
        media.write_bytes(payload)
        write_private_json(
            directory / "descriptor.json",
            {
                "version": 1,
                "request_id": attempt,
                "manifest_file": str(media),
                "manifest_sha256": hashlib.sha256(payload).hexdigest(),
            },
        )
        return {
            "file": "http://172.20.0.1:8787/kodi/youtube/manifest?request_id="
            + attempt,
            "title": source["title"],
        }

    def assert_opening_manifest_available(self, expected) -> None:
        state = self.root / "youtube"
        self.assertEqual(
            json.loads((state / "current-request.json").read_text()), expected
        )
        payload = manifest.read_manifest(
            state, {"request_id": [expected["request_id"]]}
        )
        self.assertIn(b"local-1", payload)

    def test_failed_phone_after_real_open_preserves_manifest_and_restart_identity(
        self,
    ) -> None:
        class Crash(BaseException):
            """Crash after native Open, before the fireplace promotes progress."""

        controller = self.fireplace()
        for source in self.sources:
            source["kind"] = "youtube"
        controller._resolver = self.prepared_manifest
        self.start_fireplace("previous")
        original = controller._rpc
        opening = {}

        def fail_phone(*_args: Any) -> None:
            message = "fixture phone preparation failed"
            raise RuntimeError(message)

        self.phone.prepare = fail_phone

        def after_open(method, params, deadline) -> Any:
            result = original(method, params, deadline)
            if method == "Player.Open":
                generation = self.root / "youtube/current-request.json"
                opening.update(json.loads(generation.read_text()))
                native = self.kodi.file
                self.assertIsNone(controller.preparation_identity())
                self.assertFalse(
                    controller.cancel_preparation(self.captured_preparation)
                )
                self.kodi.calls.clear()
                self.binding.action(
                    {"action": "start", "request": asdict(self.request)}
                )
                self.jobs.pop()()
                self.assertEqual(self.phone.observe(self.request).phase, "failed")
                self.assertEqual(self.kodi.file, native)
                self.assert_opening_manifest_available(opening)
                self.assertFalse(
                    any(
                        name in {"Player.Open", "Player.Stop", "Player.SetRepeat"}
                        for name, _ in self.kodi.calls
                    )
                )
                raise Crash
            return result

        controller._rpc = after_open
        with self.assertRaises(Crash):
            self.start_fireplace("opening-new")
        controller.close()
        selection = json.loads((self.root / "fireplace-selection.json").read_text())
        self.assertEqual(selection["pending"]["request_id"], "opening-new")
        self.assertEqual(selection["pending"]["phase"], "opening")
        self.assert_opening_manifest_available(opening)
        self.current_controller = None
        recovered = self.fireplace()
        recovered.observe()
        self.kodi.started -= 1
        proof = recovered.observe()
        self.assertEqual(proof["request_id"], "opening-new")
        self.assertEqual(proof["source_id"], "local-1")
        self.assertTrue(proof["progressing"])
        self.assert_opening_manifest_available(opening)
        self.assertFalse(
            any(
                name in {"Player.Open", "Player.Stop", "Player.SetRepeat"}
                for name, _ in self.kodi.calls
            )
        )
