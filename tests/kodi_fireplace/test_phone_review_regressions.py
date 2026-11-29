# Copyright (C) 2026 alex-mextner
"""Forced lifecycle interleavings covering the independent phone review findings."""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
import unittest
from contextlib import suppress
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
from uuid import uuid4

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
sys.path.insert(0, str(HOST))
import ha_youtube_cast as cast  # noqa: E402 - standalone discovery path
import ha_youtube_cast_backend as backend  # noqa: E402 - standalone discovery path
import ha_youtube_cast_runtime as runtime  # noqa: E402 - standalone discovery path
import test_phone_cast as player_fixture  # noqa: E402 - standalone discovery path
import test_phone_cast_backend as host_fixture  # noqa: E402 - standalone discovery path
import test_phone_cast_upstream as upstream_fixture  # noqa: E402 - standalone discovery path
import test_phone_real_fireplace as real_fixture  # noqa: E402 - standalone discovery path


class FireplaceDeliveryReview(real_fixture.RealFireplacePhoneTests):
    """Run the normal first-launch continuation while phone admission races it."""

    def fireplace_action(self, payload) -> dict[str, Any]:
        if payload["action"] == "stop":
            return self.fireplace().stop()
        return self.fireplace().start(payload["request_id"])

    def assert_stopped_delivery(self, result: dict[str, Any]) -> None:
        self.assertEqual(
            [params for method, params in self.kodi.calls if method == "Player.Stop"],
            [{"playerid": 1}],
        )
        self.assertIsNone(self.kodi.file)
        self.assertIsNone(self.phone.record["pending"])
        self.assertFalse(result["owned"])
        self.assertEqual(result["state"], "idle")

    def test_review_phone_admitted_after_first_open_preserves_delivery(self) -> None:
        controller = self.fireplace()
        for source in self.sources:
            source["kind"] = "youtube"
        controller._resolver = self.prepared_manifest
        original = controller._rpc
        captured = {}

        def after_open(method, params, deadline) -> Any:
            result = original(method, params, deadline)
            if method == "Player.Open":
                captured.update(
                    json.loads((self.root / "youtube/current-request.json").read_text())
                )
                self.phone.start(self.request)
                self.phone.prepare = Mock(
                    side_effect=RuntimeError("provider unavailable")
                )
                self.jobs.pop()()
            return result

        controller._rpc = after_open
        result = self.start_fireplace("first-ever")
        self.assertEqual(result["state"], "playing")
        self.assertEqual(self.kodi.repeat, "off")
        self.assertEqual(
            json.loads((self.root / "youtube/current-request.json").read_text()),
            captured,
        )
        self.assert_stopped_delivery(self.binding.fireplace({"action": "stop"}))

    def test_review_fireplace_stop_cancels_pending_phone_and_retains_stop_authority(
        self,
    ) -> None:
        self.start_fireplace("first")
        self.phone.start(self.request)
        job = self.jobs.pop()
        result = self.binding.fireplace({"action": "stop"})
        self.assert_stopped_delivery(result)
        self.kodi.calls.clear()
        job()
        self.assertFalse(any(name == "Player.Open" for name, _ in self.kodi.calls))

    def test_review_native_rpc_outage_is_bounded_and_retryable(self) -> None:
        self.phone.start(self.request)
        self.jobs.pop()()
        raw = self.phone.host._read

        def unavailable(*_args: Any, **_kwargs: Any) -> None:
            message = "rpc_unavailable"
            raise real_fixture.rotation_fixture.fireplace.FireplaceError(message)

        self.phone.host._read = unavailable
        self.assertEqual(self.phone.observe(self.request).phase, "pending")
        self.phone.host._read = raw
        self.kodi.started -= 1
        self.phone.observe(self.request)
        self.kodi.started -= 1
        self.assertEqual(self.phone.observe(self.request).phase, "playing")

    def test_review_missing_installed_provider_disables_capability_without_rpc(
        self,
    ) -> None:
        self.assertTrue(self.binding.capabilities()["ready"])
        self.kodi.calls.clear()
        self.power.calls.clear()
        (
            self.root / ".kodi/addons/plugin.video.smarttube/resources/lib/innertube.py"
        ).unlink()
        self.assertFalse(self.binding.capabilities()["ready"])
        self.assertEqual(self.kodi.calls, [])
        self.assertEqual(self.power.calls, [])

    def test_review_old_installed_adapter_disables_readiness_without_resolving(
        self,
    ) -> None:
        self.assertTrue(self.binding.capabilities()["ready"])
        self.kodi.calls.clear()
        self.power.calls.clear()
        (self.root / ".kodi/addons/plugin.video.hayoutube/default.py").write_text(
            "# old adapter"
        )
        self.assertFalse(self.binding.capabilities()["ready"])
        self.assertEqual(self.kodi.calls, [])
        self.assertEqual(self.power.calls, [])

    def test_review_missing_provider_does_not_revoke_existing_delivery_stop(
        self,
    ) -> None:
        self.start_fireplace("before-provider-loss")
        (
            self.root / ".kodi/addons/plugin.video.smarttube/resources/lib/innertube.py"
        ).unlink()
        self.assertFalse(self.binding.capabilities()["ready"])
        result = self.binding.fireplace({"action": "stop"})
        self.assert_stopped_delivery(result)


class BackendLifecycleReview(host_fixture.HostBackendTests):
    """Hold execution between the final lease check and its durable update."""

    def test_review_superseded_worker_cannot_overwrite_new_request_hashes(self) -> None:
        before_update, resume = threading.Event(), threading.Event()
        original = self.host.current
        calls = 0

        def interleave(request, lease, deadline) -> bool:
            nonlocal calls
            accepted = original(request, lease, deadline)
            if request == self.request:
                calls += 1
                if calls == 4:
                    before_update.set()
                    self.assertTrue(resume.wait(5))
            return accepted

        self.host.current = interleave
        self.controller.start(self.request)
        old = threading.Thread(target=self.jobs.pop(), daemon=True)
        old.start()
        self.assertTrue(before_update.wait(5))
        newer = replace(self.request, request_id=str(uuid4()), command_id="e" * 64)
        try:
            self.controller.start(newer)
            self.jobs.pop()()
        finally:
            resume.set()
            old.join(5)
        self.assertFalse(old.is_alive())
        row = self.controller.record["pending"]
        self.assertEqual(row["request"]["request_id"], newer.request_id)
        self.assertEqual(
            row["file_sha256"], backend.digest(backend.manifest_url(newer.request_id))
        )
        self.assertEqual(
            row["open_sha256"], backend.digest(backend.adapter_url(newer.request_id))
        )

    def test_review_post_open_cancel_keeps_identity_until_native_stop(self) -> None:
        self.opened()
        self.host.file = ""
        self.controller.cancel(self.request)
        row = self.controller.record["pending"]
        self.assertIsNotNone(row)
        self.assertEqual(row["request"], asdict(self.request))
        self.assertEqual(self.controller.observe(self.request).phase, "pending")
        self.host.file = backend.manifest_url(self.request.request_id)
        self.assertEqual(self.controller.observe(self.request).phase, "stopped")
        self.assertEqual(self.host.file, "")

    def test_review_restart_keeps_ambiguous_open_and_never_replays_it(self) -> None:
        self.opened()
        self.host.file = ""
        self.host.calls.clear()
        reloaded = self.new_controller()
        row = reloaded.record["pending"]
        self.assertIsNotNone(row)
        self.assertEqual(row["request"], asdict(self.request))
        self.assertFalse(any(name == "Player.Open" for name, *_ in self.host.calls))
        self.host.file = backend.manifest_url(self.request.request_id)
        self.assertEqual(reloaded.observe(self.request).phase, "stopped")
        self.assertEqual(self.host.file, "")

    def test_review_uncertain_stop_is_not_reported_as_success(self) -> None:
        request = self.activate()
        proof = self.controller.observe(request).proof
        original = self.host.mutate
        injected = []

        def outage(*args: Any, **kwargs: Any) -> Any:
            if args[3] == "Player.Stop":
                injected.append(args[3])
                message = "fixture transport unavailable"
                raise OSError(message)
            return original(*args, **kwargs)

        self.host.mutate = outage
        with suppress(OSError):
            self.controller.control(request, proof.file_sha256, "stop", None)
        self.assertTrue(injected, "the intended transport outage was not exercised")
        row = self.controller.record["active"]
        self.assertIsNotNone(row)
        self.assertEqual(self.controller.observe(request).phase, "pending")
        self.host.mutate = original
        self.assertEqual(self.controller.observe(request).phase, "stopped")
        self.assertEqual(self.host.file, "")


class PlayerLifecycleReview(player_fixture.PhoneCastTests):
    """Keep receiver state correlated with actual delivery completion."""

    def test_review_pending_stop_waits_for_backend_termination(self) -> None:
        request = self.start()
        self.player.stop()
        self.player.poll(self.receiver)
        self.assertEqual(self.player.request, request)
        self.receiver.on_stopped.assert_not_called()
        self.backend.observe.return_value = cast.BackendStatus("stopped")
        self.player.poll(self.receiver)
        self.receiver.on_stopped.assert_called_once()

    def test_review_matching_native_volume_and_mute_reach_upstream(self) -> None:
        request = self.activate()
        self.receiver.on_volume_changed.assert_called_once()
        self.assertEqual(self.receiver.on_volume_changed.call_args.args, (80, True))
        self.receiver.reset_mock()
        self.backend.observe.return_value = cast.BackendStatus(
            "playing", self.proof(request, volume=25, muted=False)
        )
        self.player.poll(self.receiver)
        self.receiver.on_volume_changed.assert_called_once()
        self.assertEqual(self.receiver.on_volume_changed.call_args.args, (25, False))

    def test_review_bootstrap_cannot_authorize_a_queued_mutation(self) -> None:
        journal = cast.CommandJournal(self.state / "journal.json")
        dispatcher = cast.CommandDispatcher(self.receiver, self.player, journal)
        old = Mock(code=1, name="setPlaylist")
        old.name = "setPlaylist"
        dispatcher.handle("same-connection", [old], bootstrap=True)
        self.receiver.handle.assert_not_called()

    def test_review_state_rename_fsyncs_parent_directory(self) -> None:
        actual = os.fsync
        kinds = []

        def recorded(fd) -> None:
            kinds.append(stat.S_ISDIR(os.fstat(fd).st_mode))
            return actual(fd)

        with patch.object(runtime.os, "fsync", side_effect=recorded):
            runtime.write_private_json(self.state / "receipt.json", {"version": 1})
        self.assertEqual(kinds, [False, True])


class AdmissionClockReview(upstream_fixture.PinnedPhoneReceiverTests):
    """Use actual pinned Lounge reporting with a deterministic admission clock."""

    def test_review_slow_lounge_reports_do_not_consume_backend_start_budget(
        self,
    ) -> None:
        clock = [100.0]

        def slow_report(*_args: Any, **_kwargs: Any) -> None:
            clock[0] += 12

        self.receiver.report_state = slow_report
        self.receiver.report_now_playing = slow_report
        self.player.command = cast.CommandIdentity("new-phone", 1)
        with patch("time.monotonic", side_effect=lambda: clock[0]):
            self.receiver.play("L_LUpnjgPso", 0)
            self.assertEqual(self.receiver.pending_since, self.player.started_at)
            self.receiver.tick(now=self.player.started_at + cast.START_TIMEOUT - 1)
        self.assertEqual(self.receiver.pending, "L_LUpnjgPso")
        self.backend.cancel.assert_not_called()


def load_tests(_loader, _tests, _pattern) -> unittest.TestSuite:
    """Reuse transport fixtures without duplicating their existing test suites."""
    result = unittest.TestSuite()
    for cls in (
        FireplaceDeliveryReview,
        BackendLifecycleReview,
        PlayerLifecycleReview,
        AdmissionClockReview,
    ):
        for name in unittest.defaultTestLoader.getTestCaseNames(cls):
            if name.startswith("test_review_"):
                result.addTest(cls(name))
    return result
