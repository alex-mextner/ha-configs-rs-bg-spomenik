"""Keep manual cold-start work inside the existing caller deadline."""

# Existing test discovery uses unittest and nonpackage sibling imports.
# ruff: noqa: PT009, PT027, INP001
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]


class ManualColdStartTests(unittest.TestCase):
    """Use an eleven-second fake readiness delay, never a real service start."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "manual_cold_start_host", ROOT / "scripts/host/ha-host-actions.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture host module unavailable"
            raise RuntimeError(message)
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-cold-start-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.video = self.root / "Movie.2020.mkv"
        self.video.write_bytes(b"complete fixture")
        self.clock = [0.0]
        self.revision = ["fixture:1"]
        self.opened: list[str] = []
        self.opened_at: list[float] = []
        self.catalog = self.host._media_module.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "metainfo",
            minimum_size=1,
        )
        self.catalog.add_local([self.video], "movies")
        self.controller = Mock(catalog=self.catalog)
        self.controller.refresh_for_playback.return_value = {}

    def state(self, entity: str) -> dict[str, Any]:
        if entity == "binary_sensor.projector_hdmi_connected":
            return {"state": "on"}
        return {
            "state": "on",
            "attributes": {
                "power_intent_revision": self.revision[0],
                "last_power_intent": True,
                "power_sync_target": None,
                "power_sync_error": None,
            },
        }

    def guard(self, expected: object = None, *, current: bool = False) -> Any:
        guard = self.host._power_module.ProjectorPowerGuard
        if current:
            return guard.current(state_reader=self.state)
        return guard(expected, state_reader=self.state)

    def rpc(self, method: str, params: dict[str, Any]) -> Any:
        if method == "Player.Open":
            self.opened_at.append(self.clock[0])
            self.opened.append(params["item"]["file"])
            self.clock[0] += 0.05
            return "OK"
        self.clock[0] += 0.05
        if method == "Player.GetActivePlayers":
            return [{"type": "video", "playerid": 1}]
        self.assertEqual(method, "Player.GetItem")
        return {"item": {"file": self.opened[-1]}}

    def boundary(
        self, *, enabled: bool, ready_after: float, owner_changes: bool = False
    ) -> ExitStack:
        stack = ExitStack()

        def ready(*, timeout: float, cancellation_check: Any = None) -> dict:
            self.assertLessEqual(timeout, 25)
            self.clock[0] += ready_after
            if owner_changes:
                self.revision[0] = "fixture:2"
            if cancellation_check:
                cancellation_check()
            return {}

        values = {
            "KODI_MEDIA_ENABLED": enabled,
            "_new_power_guard": self.guard,
            "_media_controller": Mock(return_value=self.controller),
            "ensure_kodi_library_setup": Mock(return_value={}),
            "start_kodi": Mock(return_value={"kodi": "started"}),
            "wait_for_kodi_jsonrpc": Mock(side_effect=ready),
            "_legacy_play_candidates": Mock(return_value=(self.video, "movies")),
            "_media_rpc": Mock(side_effect=self.rpc),
        }
        for name, value in values.items():
            stack.enter_context(patch.object(self.host, name, value))
        stack.enter_context(
            patch.object(self.host.time, "monotonic", side_effect=lambda: self.clock[0])
        )
        return stack

    def assert_cold_play(self, *, enabled: bool) -> None:
        with self.boundary(enabled=enabled, ready_after=11):
            result = self.host.kodi_play_path({"path": str(self.video)})
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(self.opened_at, [11])
        self.assertEqual(Path(self.opened[0]).resolve(), self.video)
        self.assertLess(self.clock[0], 25)

    def test_enabled_manual_play_allows_eleven_second_readiness(self) -> None:
        self.assert_cold_play(enabled=True)

    def test_legacy_manual_play_allows_eleven_second_readiness(self) -> None:
        self.assert_cold_play(enabled=False)

    def assert_expired(self, *, enabled: bool) -> None:
        with (
            self.boundary(enabled=enabled, ready_after=26),
            self.assertRaisesRegex(self.host.MediaError, "playback_deadline_exceeded"),
        ):
            self.host.kodi_play_path({"path": str(self.video)})
        self.assertEqual(self.opened, [])
        self.assertLess(self.clock[0], 35)

    def test_enabled_expiry_after_readiness_never_opens(self) -> None:
        self.assert_expired(enabled=True)

    def test_legacy_expiry_after_readiness_never_opens(self) -> None:
        self.assert_expired(enabled=False)

    def test_owner_revision_change_during_readiness_never_opens(self) -> None:
        with (
            self.boundary(enabled=True, ready_after=11, owner_changes=True),
            self.assertRaisesRegex(self.host.MediaError, "power_intent_changed"),
        ):
            self.host.kodi_play_path({"path": str(self.video)})
        self.assertEqual(self.opened, [])
