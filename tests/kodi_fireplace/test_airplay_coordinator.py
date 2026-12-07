# Copyright (C) 2026 alex-mextner
"""Exercise actual AirPlay ownership with only HA and native transports replaced."""

from __future__ import annotations

import tempfile
import time
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from test_phone_coordinator import Native, Power, cast, intent

MediaIntentCoordinator = intent.MediaIntentCoordinator
CastRejected = cast.CastRejected
CastRequest = cast.CastRequest

SESSION = "0123456789abcdef"
URL = "http://127.0.0.1:8798/airplay/" + SESSION + ".ts"
PLAYLIST = URL.removesuffix(".ts") + ".m3u"


class AirplayNative(Native):
    """Retain Kodi's native video identity, codec, pause and Stop responses."""

    media_extension = "ts"

    def __init__(self) -> None:
        super().__init__()
        self.allow_enable = True
        self.on_addon_read = None
        self.prompt = None
        self.prompt_recognized = True
        self.on_prompt_read = None
        versions = {
            "kodi.binary.global.main": ("2.0.0", "2.0.2"),
            "kodi.binary.global.general": ("1.0.4", "1.0.5"),
            "kodi.binary.global.filesystem": ("1.1.7", "1.1.8"),
            "kodi.binary.global.network": ("1.0.0", "1.0.4"),
            "kodi.binary.global.tools": ("1.0.0", "1.0.4"),
            "kodi.binary.instance.inputstream": ("3.3.0", "3.3.0"),
        }
        self.addon = {
            "addonid": "inputstream.ha-airplay",
            "version": "21.3.7.1",
            "path": "/home/ultra/.kodi/addons/inputstream.ha-airplay/",
            "broken": "",
            "enabled": True,
            "dependencies": [
                {
                    "addonid": key,
                    "minversion": value[0],
                    "version": value[1],
                    "optional": False,
                }
                for key, value in versions.items()
            ],
        }

    def addon_rpc(self, method, params) -> Any:
        if params.get("addonid") != "inputstream.ha-airplay":
            message = "Unexpected addon identity"
            raise AssertionError(message)
        if method == "Addons.GetAddonDetails":
            result = deepcopy(self.addon)
            if self.on_addon_read:
                self.on_addon_read()
            return {"addon": result}
        if method != "Addons.SetAddonEnabled":
            message = "Unexpected addon method"
            raise AssertionError(message)
        if self.allow_enable:
            self.addon["enabled"] = params["enabled"]
        return "OK"

    def gui_rpc(self, method, params) -> Any:
        if method == "GUI.GetProperties":
            return {"currentwindow": {"id": 10100 if self.prompt else 10000}}
        if method == "XBMC.GetInfoLabels":
            result = {
                "Control.GetLabel(1)": self.prompt[0],
                "Control.GetLabel(9)": self.prompt[1],
            }
            if self.on_prompt_read:
                self.on_prompt_read()
            return result
        if method == "XBMC.GetInfoBooleans":
            return dict.fromkeys(params["booleans"], self.prompt_recognized)
        if method == "Input.Back":
            self.prompt = None
        return "OK"

    def actors(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            (method, params)
            for method, params in super().actors()
            if not method.startswith(("Addons.Get", "GUI.Get", "XBMC.Get"))
        ]

    def rpc(self, method, params, deadline) -> Any:
        result = super().rpc(method, params, deadline)
        if method.startswith("Addons."):
            return self.addon_rpc(method, params)
        if method.startswith(("GUI.", "XBMC.")) or method == "Input.Back":
            return self.gui_rpc(method, params)
        if method == "Player.Open" and self.file.endswith(".m3u"):
            self.file = self.file.removesuffix(".m3u") + "." + self.media_extension
        if method == "Player.Stop":
            self.file = None
        if method == "Player.GetProperties":
            return {
                "speed": 1,
                "currentvideostream": {"codec": "h264", "width": 1920, "height": 1080},
            }
        return result


class AirplayCoordinatorTests(unittest.TestCase):
    """A delayed background request must never recover authority after cancellation."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="airplay-authority-")
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "media-intent.json"
        self.power, self.native = Power(), AirplayNative()
        self.cancelled = []
        self.coordinator = self.make()
        self.deadline = time.monotonic() + 20

    def make(self) -> MediaIntentCoordinator:
        return MediaIntentCoordinator(
            self.path,
            self.power,
            self.native.rpc,
            fireplace_identity=lambda: "old-preparation",
            cancel_fireplace=self.cancelled.append,
        )

    def on(self) -> None:
        self.power.value = replace(
            self.power.value, display_on=True, kodi_on=True, last_on=True
        )

    def playing(self) -> str:
        lease = self.coordinator.reserve_airplay(SESSION, URL)
        self.coordinator.activate_airplay(SESSION, lease, self.deadline)
        self.assertEqual(
            self.coordinator.observe_airplay(SESSION, lease, self.deadline), "playing"
        )
        return lease

    def test_reservation_has_no_power_or_native_io(self) -> None:
        lease = self.coordinator.reserve_airplay(SESSION, URL)
        self.assertEqual(self.coordinator.record["owner"], "airplay")
        self.assertEqual(self.coordinator.record["lease"], lease)
        self.assertEqual(self.power.calls, [])
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.cancelled, [])

    def test_explicit_airplay_uses_power_gate_and_exact_native_transport(self) -> None:
        lease = self.playing()
        self.assertEqual(self.power.calls.count("wake"), 1)
        self.assertEqual(self.cancelled, ["old-preparation"])
        self.assertEqual(
            self.native.actors(),
            [
                (
                    "Player.Open",
                    {"item": {"file": PLAYLIST}, "options": {"repeat": "off"}},
                )
            ],
        )
        self.assertEqual(self.coordinator.record["owner"], "airplay")
        self.assertEqual(self.coordinator.record["request"]["url"], URL)
        self.assertEqual(self.native.file, URL)
        self.assertEqual(self.coordinator.record["deliveries"][0]["lease"], lease)

    def test_framed_url_retains_exact_authority_after_playlist_expansion(self) -> None:
        url = URL.removesuffix(".ts") + ".flv"
        self.native.media_extension = "flv"
        lease = self.coordinator.reserve_airplay(SESSION, url)
        self.coordinator.activate_airplay(SESSION, lease, self.deadline)
        self.assertEqual(self.native.file, url)
        self.assertEqual(self.coordinator.record["request"]["url"], url)
        self.assertEqual(
            self.coordinator.observe_airplay(SESSION, lease, self.deadline), "playing"
        )
        self.assertEqual(self.native.actors()[0][1]["item"]["file"], PLAYLIST)
        self.native.file = URL
        self.native.calls.clear()
        self.assertEqual(
            self.coordinator.observe_airplay(SESSION, lease, self.deadline), "cancelled"
        )
        self.coordinator.settle_airplay(SESSION, lease, self.deadline)
        self.assertEqual(self.native.actors(), [])

    def activate_framed(self) -> None:
        self.native.media_extension = "flv"
        url = URL.removesuffix(".ts") + ".flv"
        lease = self.coordinator.reserve_airplay(SESSION, url)
        self.coordinator.activate_airplay(SESSION, lease, self.deadline)

    def test_disabled_private_consumer_is_enabled_and_read_back_before_open(
        self,
    ) -> None:
        self.native.addon["enabled"] = False
        self.activate_framed()
        calls = [
            method
            for method, _ in self.native.calls
            if method.startswith("Addons.") or method == "Player.Open"
        ]
        self.assertEqual(
            calls,
            [
                "Addons.GetAddonDetails",
                "Addons.SetAddonEnabled",
                "Addons.GetAddonDetails",
                "Player.Open",
            ],
        )
        self.assertEqual(
            self.native.actors()[0],
            (
                "Addons.SetAddonEnabled",
                {"addonid": "inputstream.ha-airplay", "enabled": True},
            ),
        )
        self.assertEqual(self.native.file, URL.removesuffix(".ts") + ".flv")

    def test_enable_ack_without_enabled_readback_cannot_open(self) -> None:
        self.native.addon["enabled"] = False
        self.native.allow_enable = False
        with self.assertRaises(CastRejected):
            self.activate_framed()
        self.assertEqual(
            [method for method, _ in self.native.actors()], ["Addons.SetAddonEnabled"]
        )
        self.assertIsNone(self.native.file)

    def test_unexpected_consumer_identity_or_dependency_cannot_enable(self) -> None:
        for index, changes in enumerate(
            (
                {"version": "21.3.7.2"},
                {"path": "/unrelated/inputstream.ha-airplay/"},
                {"dependencies": [{"addonid": "unrelated.service", "optional": False}]},
            )
        ):
            with self.subTest(changes=changes):
                self.path = Path(self.temporary.name) / f"invalid-addon-{index}.json"
                self.power, self.native = Power(), AirplayNative()
                self.coordinator = self.make()
                self.native.addon.update(changes, enabled=False)
                with self.assertRaises(CastRejected):
                    self.activate_framed()
                self.assertEqual(self.native.actors(), [])

    def test_new_off_during_consumer_read_prevents_enable_and_open(self) -> None:
        self.on()
        self.native.addon["enabled"] = False
        self.native.on_addon_read = lambda: setattr(
            self.power,
            "value",
            replace(self.power.value, revision="new-off", target=False),
        )
        with self.assertRaises(CastRejected):
            self.activate_framed()
        self.assertEqual(self.native.actors(), [])

    def test_cancel_during_consumer_read_prevents_enable_and_open(self) -> None:
        self.on()
        self.native.addon["enabled"] = False
        self.native.on_addon_read = self.coordinator.cancel_media_intent
        with self.assertRaises(CastRejected):
            self.activate_framed()
        self.assertEqual(self.native.actors(), [])

    def install_prompt(self) -> None:
        self.native.addon["enabled"] = False
        self.native.prompt = (
            "Disabled add-ons",
            "Would you like to enable this add-on?\nHome Assistant AirPlay inputstream",
        )

    def test_exact_first_discovery_prompt_is_closed_before_api_enable(self) -> None:
        self.install_prompt()
        self.activate_framed()
        self.assertEqual(
            [method for method, _ in self.native.actors()],
            ["Input.Back", "Addons.SetAddonEnabled", "Player.Open"],
        )
        self.assertIsNone(self.native.prompt)
        self.assertTrue(self.native.addon["enabled"])

    def test_already_enabled_consumer_can_close_its_pending_startup_prompt(
        self,
    ) -> None:
        self.install_prompt()
        self.native.addon["enabled"] = True
        self.activate_framed()
        self.assertEqual(
            [method for method, _ in self.native.actors()],
            ["Input.Back", "Player.Open"],
        )
        self.assertTrue(self.native.addon["enabled"])

    def test_new_off_during_second_prompt_snapshot_prevents_back(self) -> None:
        self.on()
        self.install_prompt()
        reads = []

        def off_after_second_read() -> None:
            reads.append(True)
            if len(reads) == 2:
                self.power.value = replace(
                    self.power.value, revision="new-off", target=False
                )

        self.native.on_prompt_read = off_after_second_read
        with self.assertRaises(CastRejected):
            self.activate_framed()
        self.assertEqual(self.native.actors(), [])
        self.assertIsNotNone(self.native.prompt)

    def test_unrelated_yes_no_dialog_is_preserved(self) -> None:
        self.install_prompt()
        self.native.prompt = (
            "Remove add-on",
            "Remove this add-on?\nAnother inputstream",
        )
        self.native.prompt_recognized = False
        with self.assertRaises(CastRejected):
            self.activate_framed()
        self.assertEqual(self.native.actors(), [])
        self.assertIsNotNone(self.native.prompt)

    def test_other_addon_startup_dialog_is_preserved(self) -> None:
        self.install_prompt()
        self.native.prompt = (
            "Disabled add-ons",
            "Would you like to enable this add-on?\nAnother inputstream",
        )
        with self.assertRaises(CastRejected):
            self.activate_framed()
        self.assertEqual(self.native.actors(), [])
        self.assertIsNotNone(self.native.prompt)

    def test_new_off_during_prompt_read_prevents_back_enable_and_open(self) -> None:
        self.on()
        self.install_prompt()
        self.native.on_prompt_read = lambda: setattr(
            self.power,
            "value",
            replace(self.power.value, revision="new-off", target=False),
        )
        with self.assertRaises(CastRejected):
            self.activate_framed()
        self.assertEqual(self.native.actors(), [])
        self.assertIsNotNone(self.native.prompt)

    def test_playlist_itself_cannot_be_claimed_as_a_playing_transport(self) -> None:
        lease = self.coordinator.reserve_airplay(SESSION, URL)
        self.coordinator.activate_airplay(SESSION, lease, self.deadline)
        self.native.file = PLAYLIST
        self.native.calls.clear()
        self.assertEqual(
            self.coordinator.observe_airplay(SESSION, lease, self.deadline), "cancelled"
        )
        self.assertEqual(
            self.coordinator.settle_airplay(SESSION, lease, self.deadline), "pending"
        )
        self.assertEqual(self.native.actors(), [])

    def test_cancel_before_worker_prevents_all_power_and_native_work(self) -> None:
        lease = self.coordinator.reserve_airplay(SESSION, URL)
        self.coordinator.cancel_airplay(SESSION, lease)
        with self.assertRaises(CastRejected):
            self.coordinator.activate_airplay(SESSION, lease, self.deadline)
        self.assertEqual(self.power.calls, [])
        self.assertEqual(self.native.calls, [])

    def test_new_phone_admission_fences_queued_airplay(self) -> None:
        lease = self.coordinator.reserve_airplay(SESSION, URL)
        request = CastRequest(str(uuid4()), str(uuid4()), "c" * 64, "L_LUpnjgPso", 0)
        self.coordinator.claim(request, self.deadline)
        self.power.calls.clear()
        self.native.calls.clear()
        with self.assertRaises(CastRejected):
            self.coordinator.activate_airplay(SESSION, lease, self.deadline)
        self.assertEqual(self.power.calls, [])
        self.assertEqual(self.native.calls, [])

    def test_new_fireplace_admission_fences_queued_airplay(self) -> None:
        self.on()
        lease = self.coordinator.reserve_airplay(SESSION, URL)
        self.coordinator.admit_fireplace("new-human-fireplace", self.deadline)
        self.native.calls.clear()
        with self.assertRaises(CastRejected):
            self.coordinator.activate_airplay(SESSION, lease, self.deadline)
        self.assertEqual(self.coordinator.record["owner"], "fireplace")
        self.assertEqual(self.native.actors(), [])

    def test_new_off_intent_prevents_airplay_wake(self) -> None:
        lease = self.coordinator.reserve_airplay(SESSION, URL)
        self.power.before_dispatch = lambda: setattr(
            self.power,
            "value",
            replace(self.power.value, revision="human-off", target=False),
        )
        with self.assertRaises(CastRejected):
            self.coordinator.activate_airplay(SESSION, lease, self.deadline)
        self.assertNotIn("wake", self.power.calls)
        self.assertEqual(self.native.actors(), [])

    def test_manual_native_replacement_during_preparation_prevents_open(self) -> None:
        self.on()
        self.native.file = "/previous.mkv"
        lease = self.coordinator.reserve_airplay(SESSION, URL)
        reads = []

        def replace_after_snapshot() -> None:
            reads.append(True)
            if len(reads) == 2:
                self.native.file = "/new-human-selection.mkv"

        self.native.on_read = replace_after_snapshot
        with self.assertRaises(CastRejected):
            self.coordinator.activate_airplay(SESSION, lease, self.deadline)
        self.assertEqual(self.native.actors(), [])
        self.assertEqual(self.native.file, "/new-human-selection.mkv")

    def test_pause_resume_and_stop_cannot_touch_a_replacement(self) -> None:
        lease = self.playing()
        self.native.file = "/new-human-selection.mkv"
        self.native.calls.clear()
        for operation in ("pause", "resume"):
            with self.subTest(operation=operation), self.assertRaises(CastRejected):
                self.coordinator.control_airplay(
                    SESSION, lease, operation, self.deadline
                )
        self.coordinator.cancel_airplay(SESSION, lease)
        self.assertEqual(
            self.coordinator.settle_airplay(SESSION, lease, self.deadline), "superseded"
        )
        self.assertEqual(self.native.actors(), [])

    def test_active_stop_is_exact_and_late_job_cannot_open_again(self) -> None:
        lease = self.playing()
        self.native.calls.clear()
        self.coordinator.cancel_airplay(SESSION, lease)
        self.assertEqual(
            self.coordinator.settle_airplay(SESSION, lease, self.deadline), "stopped"
        )
        self.assertEqual(
            self.coordinator.settle_airplay(SESSION, lease, self.deadline), "stopped"
        )
        with self.assertRaises(CastRejected):
            self.coordinator.activate_airplay(SESSION, lease, self.deadline)
        self.assertEqual(self.native.actors(), [("Player.Stop", {"playerid": 1})])

    def test_settling_old_delivery_does_not_revoke_new_session(self) -> None:
        lease = self.playing()
        new_session = "abcdef0123456789"
        new_url = "http://127.0.0.1:8798/airplay/" + new_session + ".ts"
        new_lease = self.coordinator.reserve_airplay(new_session, new_url)
        self.assertEqual(
            self.coordinator.settle_airplay(SESSION, lease, self.deadline), "stopped"
        )
        self.assertEqual(self.coordinator.record["lease"], new_lease)
        self.coordinator.activate_airplay(new_session, new_lease, self.deadline)
        self.assertEqual(self.native.file, new_url)

    def test_restart_preserves_cleanup_authority_without_replaying_start(self) -> None:
        lease = self.playing()
        restored = self.make()
        self.assertTrue(restored.valid)
        self.native.calls.clear()
        with self.assertRaises(CastRejected):
            restored.activate_airplay(SESSION, lease, self.deadline)
        self.assertEqual(
            restored.settle_airplay(SESSION, lease, self.deadline), "stopped"
        )
        self.assertEqual(self.native.actors(), [("Player.Stop", {"playerid": 1})])

    def test_arbitrary_urls_are_rejected_before_reservation(self) -> None:
        for url in (
            "https://example.invalid/movie.ts",
            URL + "?secret=1",
            PLAYLIST,
            URL.replace("127.0.0.1", "localhost"),
            URL.replace(SESSION, "0" * 16),
        ):
            with self.subTest(url=url), self.assertRaises(CastRejected):
                self.coordinator.reserve_airplay(SESSION, url)
        self.assertIsNone(self.coordinator.record)
        self.assertEqual(self.power.calls, [])
        self.assertEqual(self.native.calls, [])

    def test_explicit_power_shutdown_revokes_pending_session_locally(self) -> None:
        lease = self.coordinator.reserve_airplay(SESSION, URL)
        self.coordinator.cancel_media_intent()
        with self.assertRaises(CastRejected):
            self.coordinator.activate_airplay(SESSION, lease, self.deadline)
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.power.calls, [])
