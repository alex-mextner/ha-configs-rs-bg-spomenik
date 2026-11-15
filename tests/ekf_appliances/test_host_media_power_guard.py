# The repository runs these checks with stdlib unittest; preserve its assertions.
# Keep the existing nonpackage pytest/unittest sibling-import convention.
# ruff: noqa: INP001, PT009, PT027
"""Authoritative power cancellation at the bridge boundary; no live requests."""

import copy
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]


def load(name, filename) -> Any:
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts/host" / filename
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PowerStateTests(unittest.TestCase):
    """Isolated PowerStateTests test boundary."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.power = load("power_state_test", "ha_media_power_guard.py")

    def setUp(self) -> None:
        self.projector = {
            "state": "on",
            "attributes": {
                "power_intent_revision": 7,
                "last_power_intent": True,
                "power_sync_target": None,
                "power_sync_error": None,
            },
        }
        self.hdmi = {"state": "on"}

    def reader(self, entity) -> Any:
        return copy.deepcopy(
            self.projector if entity == "media_player.projector" else self.hdmi
        )

    def test_production_string_revision_remains_opaque(self) -> None:
        revision = "f4a4e811aa2e4678a8d76180202d5c33:7"
        self.projector["attributes"]["power_intent_revision"] = revision
        guard = self.power.ProjectorPowerGuard(revision, state_reader=self.reader)
        guard.check()
        self.projector["attributes"]["power_intent_revision"] = (
            "11111111111111111111111111111111:7"
        )
        with self.assertRaisesRegex(
            self.power.PowerGuardError, self.power.INTENT_CHANGED
        ):
            guard.check()

    def test_same_revision_with_confirmed_hdmi_is_ready(self) -> None:
        self.power.ProjectorPowerGuard("7", state_reader=self.reader).check()

    def test_changed_intent_cancels_even_when_projector_still_looks_on(self) -> None:
        guard = self.power.ProjectorPowerGuard(7, state_reader=self.reader)
        guard.check()
        self.projector["attributes"]["power_intent_revision"] = 8
        with self.assertRaisesRegex(self.power.PowerGuardError, "power_intent_changed"):
            guard.check()

    def test_off_unknown_or_disconnected_state_fails_closed(self) -> None:
        guard = self.power.ProjectorPowerGuard(7, state_reader=self.reader)
        for state in ("off", "unknown", "unavailable"):
            self.projector["state"] = state
            with (
                self.subTest(state=state),
                self.assertRaisesRegex(
                    self.power.PowerGuardError, "projector_not_ready"
                ),
            ):
                guard.check()
        self.projector["state"] = "on"
        self.hdmi["state"] = "off"
        with self.assertRaisesRegex(self.power.PowerGuardError, "projector_not_ready"):
            guard.check()

    def test_missing_intent_is_not_an_unconditional_play_request(self) -> None:
        with self.assertRaisesRegex(self.power.PowerGuardError, "revision_required"):
            self.power.ProjectorPowerGuard(None, state_reader=self.reader)

    def test_loopback_request_does_not_follow_redirects_or_use_proxy_environment(
        self,
    ) -> None:
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"state":"on","attributes":{}}'
        opener = Mock()
        opener.open.return_value = response
        with (
            patch.dict(os.environ, {"HA_TOKEN": "fixture-ha-token"}),
            patch.object(
                self.power.urllib.request, "build_opener", return_value=opener
            ) as build,
        ):
            self.power.read_state("media_player.projector")
        request = opener.open.call_args.args[0]
        self.assertEqual(
            request.full_url, "http://127.0.0.1:8123/api/states/media_player.projector"
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer fixture-ha-token")
        self.assertEqual(build.call_args.args[0].proxies, {})
        redirect = build.call_args.args[1]
        self.assertIsNone(
            redirect.redirect_request(
                request, None, 302, "Found", {}, "https://example.invalid"
            )
        )


class PlaybackCancellationTests(unittest.TestCase):
    """Isolated PlaybackCancellationTests test boundary."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.host = load("playback_cancellation_test", "ha-host-actions.py")

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-media-cancel-")
        self.addCleanup(temporary.cleanup)
        self.file = Path(temporary.name) / "Feature.mkv"
        self.file.write_bytes(b"fixture")
        self.selected = {
            "content_key": "movie:fixture",
            "torrent_hash": "a" * 40,
            "asset_id": "a" * 40 + ":1",
            "library_path": str(self.file),
            "resume": {},
        }
        self.payload = {
            key: self.selected[key]
            for key in ("content_key", "torrent_hash", "asset_id")
        }
        self.payload["expected_power_intent_revision"] = 7
        self.controller = Mock()
        self.controller.catalog.select_exact.return_value = self.selected
        self.guard = Mock()
        self.cancelled = False

        def check() -> Any:
            if self.cancelled:
                raise self.host._power_module.PowerGuardError(
                    self.host._power_module.INTENT_CHANGED
                )

        self.guard.check.side_effect = check
        self.rpc = Mock(side_effect=self.rpc_result)
        for name, value in (
            ("_media_controller", Mock(return_value=self.controller)),
            ("_new_power_guard", Mock(return_value=self.guard)),
            ("ensure_kodi_library_setup", Mock()),
            ("start_kodi", Mock(return_value={"started": True})),
            ("wait_for_kodi_jsonrpc", Mock()),
            ("_media_rpc", self.rpc),
        ):
            patcher = patch.object(self.host, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def rpc_result(self, method, params) -> Any:
        if method == "Player.GetActivePlayers":
            return [{"type": "video", "playerid": 1}]
        if method == "Player.GetItem":
            return {"item": {"file": str(self.file)}}
        return "OK"

    def assert_not_opened(self) -> Any:
        self.assertNotIn(
            "Player.Open", [call.args[0] for call in self.rpc.call_args_list]
        )

    def test_incomplete_identity_fails_before_any_power_or_player_action(self) -> None:
        del self.payload["asset_id"]
        with self.assertRaisesRegex(
            self.host.MediaError, "exact_media_identity_required"
        ):
            self.host.kodi_media_play(self.payload)
        self.host.start_kodi.assert_not_called()
        self.assert_not_opened()

    def test_cancellation_before_start_preserves_existing_kodi_session(self) -> None:
        self.cancelled = True
        with self.assertRaisesRegex(self.host.MediaError, "power_intent_changed"):
            self.host.kodi_media_play(self.payload)
        self.host.start_kodi.assert_not_called()
        self.assert_not_opened()

    def test_cancellation_while_waiting_for_rpc_prevents_player_open(self) -> None:
        def waiting(**kwargs: Any) -> Any:
            self.cancelled = True
            kwargs["cancellation_check"]()

        self.host.wait_for_kodi_jsonrpc.side_effect = waiting
        with self.assertRaisesRegex(self.host.MediaError, "power_intent_changed"):
            self.host.kodi_media_play(self.payload)
        self.assert_not_opened()

    def test_cancellation_during_refresh_prevents_player_open(self) -> None:
        def refresh(_deadline: float) -> None:
            self.cancelled = True

        self.controller.refresh_for_playback.side_effect = refresh
        with self.assertRaisesRegex(self.host.MediaError, "power_intent_changed"):
            self.host.kodi_media_play(self.payload)
        self.assert_not_opened()

    def test_off_intent_during_final_hdmi_read_prevents_player_open(self) -> None:
        revision = "f4a4e811aa2e4678a8d76180202d5c33:7"
        projector = {
            "state": "on",
            "attributes": {
                "power_intent_revision": revision,
                "last_power_intent": True,
                "power_sync_target": None,
                "power_sync_error": None,
            },
        }
        phase = {"after_refresh": False}
        self.controller.refresh_for_playback.side_effect = lambda _deadline: (
            phase.update(after_refresh=True)
        )

        def reader(entity: str) -> dict[str, Any]:
            if entity == "binary_sensor.projector_hdmi_connected":
                if phase["after_refresh"]:
                    projector["attributes"]["power_intent_revision"] = (
                        "f4a4e811aa2e4678a8d76180202d5c33:8"
                    )
                    projector["attributes"]["last_power_intent"] = False
                return {"state": "on"}
            return copy.deepcopy(projector)

        self.host._new_power_guard.return_value = (
            self.host._power_module.ProjectorPowerGuard(revision, state_reader=reader)
        )
        self.payload["expected_power_intent_revision"] = revision
        with self.assertRaisesRegex(self.host.MediaError, "power_intent_changed"):
            self.host.kodi_media_play(self.payload)
        self.assert_not_opened()

    def test_play_and_confirmation_keep_the_exact_selected_asset(self) -> None:
        result = self.host.kodi_media_play(self.payload)
        self.assertEqual(result["selection"]["asset_id"], self.payload["asset_id"])
        expected = (
            self.payload["content_key"],
            self.payload["torrent_hash"],
            self.payload["asset_id"],
        )
        self.assertEqual(
            [call.args for call in self.controller.catalog.select_exact.call_args_list],
            [expected, expected],
        )
        self.rpc.assert_any_call(
            "Player.Open",
            {"item": {"file": str(self.file)}, "options": {"resume": True}},
        )
        self.assertGreaterEqual(self.guard.check.call_count, 5)


if __name__ == "__main__":
    unittest.main()
