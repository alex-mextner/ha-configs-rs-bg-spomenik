"""Shared media admission must preserve fireplace leases and native EOF proof."""

from __future__ import annotations

import importlib.util
import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import test_natural_advance as native_fixtures
import test_rotation as fixtures


class IntentSeamTests(fixtures.FixtureBase):
    """Exercise the public seam using real controller and native transport fixtures."""

    multi = fixtures.RotationCases.multi
    event = native_fixtures.NativeAdvanceTests.event
    deliver = native_fixtures.NativeAdvanceTests.deliver
    arm = native_fixtures.NativeAdvanceTests.arm

    def actors(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            call
            for call in self.kodi.calls
            if call[0] in {"Player.Open", "Player.Stop", "Player.SetRepeat"}
        ]

    def test_cancel_preparation_keeps_active_delivery_across_restart(self) -> None:
        controller = self.multi()
        controller.start("active")
        active_file = self.kodi.file
        entered = threading.Event()
        errors = []

        def resolve(source, _deadline) -> dict[str, Any]:
            entered.set()
            controller._cancelled.wait(1)
            return {"file": source["path"]}

        controller._resolver = resolve

        def launch() -> None:
            try:
                controller.next("queued")
            except fixtures.fireplace.FireplaceError as error:
                errors.append(str(error))

        worker = threading.Thread(target=launch)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            captured = controller.preparation_identity()
            before = self.actors()
            self.assertTrue(controller.cancel_preparation(captured))
        finally:
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertIn("cancelled", errors)
        self.assertEqual(self.actors(), before)
        self.assertEqual(self.kodi.file, active_file)
        self.assertEqual(controller.delivery_identities()[0]["request_id"], "active")
        durable = json.loads(controller._generation.read_text())
        self.assertFalse(durable["cancelled"])
        self.assertTrue(durable["preparation_cancelled"])
        controller.close()
        restarted = self.multi()
        restarted.observe()
        self.assertEqual(self.actors(), before)
        self.assertEqual(self.kodi.file, active_file)
        restarted.next("new-intent")
        after = self.actors()
        self.assertFalse(restarted.cancel_preparation(captured))
        self.assertEqual(self.actors(), after)
        self.assertEqual(restarted.delivery_identities()[0]["intent_id"], "new-intent")

    def test_automatic_children_keep_intent_and_eof_is_visible_before_cleanup(
        self,
    ) -> None:
        self.kodi.repeat = "all"
        controller = self.multi()
        controller.start("human-command")
        self.arm(controller)
        end = self.event(controller, "ended")
        original = controller._rpc
        settlements = []

        def observe_cleanup(method, params, deadline) -> Any:
            if method == "Player.SetRepeat" and params["repeat"] == "all":
                settlements.append(controller.delivery_identities())
            return original(method, params, deadline)

        controller._rpc = observe_cleanup
        self.kodi.file, self.kodi.speed = None, 0
        self.deliver(controller, end)
        self.assertEqual(len(settlements), 1)
        self.assertEqual(settlements[0][0]["phase"], "ended")
        self.assertEqual(settlements[0][0]["intent_id"], "human-command")
        child = controller.delivery_identities()[0]
        self.assertEqual(child["phase"], "active")
        self.assertEqual(child["intent_id"], "human-command")
        self.assertNotEqual(child["request_id"], "human-command")
        controller.next("new-human-command")
        self.assertEqual(
            controller.delivery_identities()[0]["intent_id"], "new-human-command"
        )

    def test_eof_without_repeat_mutation_remains_visible_at_next_open(self) -> None:
        controller = self.multi()
        controller.start("human-command")
        self.arm(controller)
        ended = self.event(controller, "ended")
        seen = []
        original = controller._rpc

        def observe_open(method, params, deadline) -> Any:
            if method == "Player.Open":
                seen.extend(controller.delivery_identities())
            return original(method, params, deadline)

        controller._rpc = observe_open
        self.kodi.file, self.kodi.speed = None, 0
        self.deliver(controller, ended)
        self.assertEqual({row["phase"] for row in seen}, {"ended", "opening"})
        self.assertEqual({row["intent_id"] for row in seen}, {"human-command"})
        self.assertEqual(len({row["request_id"] for row in seen}), 2)
        self.assertEqual(
            {row["phase"] for row in controller.delivery_identities()}, {"active"}
        )

    def test_absence_cannot_publish_native_ended_authority(self) -> None:
        controller = self.multi()
        controller.start("human-command")
        self.arm(controller)
        captured = []
        original = controller._rpc

        def observe_rpc(method, params, deadline) -> Any:
            captured.extend(controller.delivery_identities())
            return original(method, params, deadline)

        controller._rpc = observe_rpc
        self.kodi.file, self.kodi.speed = None, 0
        controller.observe()
        self.assertNotIn("ended", {row["phase"] for row in captured})
        self.assertNotIn(
            "ended", {row["phase"] for row in controller.delivery_identities()}
        )

    def test_controller_dispatch_and_raw_transport_do_not_recurse(self) -> None:
        path = Path(fixtures.fireplace.__file__).with_name("ha_host_fireplace.py")
        spec = importlib.util.spec_from_file_location("intent_seam_endpoints", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        transport = Mock(return_value={"ok": True, "body": {"result": "native-result"}})
        endpoint = module.FireplaceEndpoints(transport, self.root, ValueError)
        captured = []

        def admit(method, params, deadline) -> Any:
            captured.append(method)
            return endpoint.rpc(method, params, deadline)

        endpoint.bind_media_rpc(admit)
        controller = Mock()
        with patch.object(
            module._fireplace_module, "FireplaceController", return_value=controller
        ) as factory:
            endpoint.controller()
            bound = factory.call_args.args[0]
        self.assertEqual(
            bound("Player.GetActivePlayers", {}, time.monotonic() + 1), "native-result"
        )
        self.assertEqual(captured, ["Player.GetActivePlayers"])
        endpoint.rpc("Player.GetActivePlayers", {}, time.monotonic() + 1)
        self.assertEqual(len(captured), 1)
        self.assertEqual(transport.call_count, 2)
        with self.assertRaisesRegex(RuntimeError, "already_created"):
            endpoint.bind_media_rpc(admit)
